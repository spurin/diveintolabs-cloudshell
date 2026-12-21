#!/usr/bin/env python3
"""Parallel image prefetch through the Docker registry mirror, then `docker load`.

In Cloud Shell, dockerd was seen carrying a whole pull over one data connection
to the mirror (eleven layers in flight, one socket receiving), and a single
connection to the Google mirror runs at ~1-4 MB/s.  This fetches layers as
byte-range chunks over many connections (DNS resolved once and pinned),
redials connections that crawl, and verifies the sha256 of every index,
manifest, config and layer.

Images are downloaded largest first, one after another, and each is streamed
into its own `docker load` as soon as its layers are complete, so unpacking
overlaps the remaining downloads.  Images that share layers are loaded together.

run.sh uses it as a warm-up: a later `docker pull` of the same index digest
finds every layer present and completes in under a second, keeping the normal
image identity.  Exit 0 on success; non-zero means "let docker pull do it".

usage: pfetch.py [-j WORKERS] [-c CHUNK_MB] [-k] REPO[:TAG][@DIGEST] ...
"""
import argparse, hashlib, http.client, io, json, os, platform, shutil, socket
import ssl, subprocess, sys, tarfile, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlsplit

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
SPEED_FLOOR = 256 * 1024      # bytes/s below which a connection is redialled
SPEED_WINDOW = 4.0            # seconds per speed check
READ_TIMEOUT = 6.0            # no bytes for this long -> redial
MAX_TRIES = 30
CTX = ssl.create_default_context()


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def mirror_url():
    out = subprocess.run(
        ["docker", "info", "--format", "{{json .RegistryConfig.Mirrors}}"],
        capture_output=True, text=True, check=True).stdout.strip()
    mirrors = json.loads(out or "null") or []
    if not mirrors:
        raise SystemExit("pfetch: no registry mirror configured")
    return mirrors[0].rstrip("/")


def resolve(host):
    for attempt in range(8):
        try:
            return socket.getaddrinfo(host, 443, socket.AF_INET,
                                      socket.SOCK_STREAM)[0][4][0]
        except OSError:
            time.sleep(0.5 * (attempt + 1))
    raise SystemExit(f"pfetch: cannot resolve {host}")


class Pinned:
    """HTTPS to a host via a pinned IP, so a burst of connections makes no DNS lookups."""

    def __init__(self, host):
        self.host, self.ip, self.lock = host, resolve(host), threading.Lock()

    def ip_for(self, host):
        if host == self.host:
            return self.ip
        return resolve(host)

    def connect(self, host):
        sock = socket.create_connection((self.ip_for(host), 443), timeout=5)
        conn = http.client.HTTPSConnection(host, 443, context=CTX)
        conn.sock = CTX.wrap_socket(sock, server_hostname=host)
        conn.sock.settimeout(READ_TIMEOUT)
        return conn

    def open(self, url, headers):
        """GET url following redirects; returns (conn, response) at the final hop."""
        for _ in range(5):
            u = urlsplit(url)
            conn = self.connect(u.netloc)
            path = u.path + ("?" + u.query if u.query else "")
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                resp.read()
                conn.close()
                url = resp.getheader("Location")
                if url.startswith("/"):
                    url = f"{u.scheme}://{u.netloc}{url}"
                continue
            return conn, resp
        raise IOError("too many redirects")

    def get_small(self, url, accept=None):
        hdr = {"Accept": accept} if accept else {}
        for attempt in range(MAX_TRIES):
            try:
                conn, resp = self.open(url, hdr)
                body = resp.read()
                conn.close()
                if resp.status == 200:
                    return body, resp.getheader("Content-Type", "")
                if resp.status not in (429, 500, 502, 503, 504):
                    raise SystemExit(f"pfetch: {url} -> HTTP {resp.status}")
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(min(0.3 * (attempt + 1), 3))
        raise SystemExit(f"pfetch: giving up on {url}")


def parse_ref(ref):
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    name, tag = ref, "latest"
    if ":" in ref.rsplit("/", 1)[-1]:
        name, tag = ref.rsplit(":", 1)
    if name.startswith("docker.io/"):
        name = name[len("docker.io/"):]
    repo = name if "/" in name else f"library/{name}"
    return repo, tag, digest, f"docker.io/{repo}:{tag}"


def host_platform():
    m = platform.machine().lower()
    return {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(m, m)


class Image:
    def __init__(self, repo, name, tag, mdig, mtype, msize, cdig, layers):
        self.repo, self.name, self.tag = repo, name, tag
        self.mdig, self.mtype, self.msize, self.cdig = mdig, mtype, msize, cdig
        self.layers = layers                      # [(digest, size), ...]
        self.size = sum(size for _, size in layers)

    def blobs(self):
        return [self.mdig, self.cdig] + [d for d, _ in self.layers]

    def entry(self, arch):
        return {"mediaType": self.mtype, "digest": self.mdig, "size": self.msize,
                "platform": {"os": "linux", "architecture": arch},
                "annotations": {"io.containerd.image.name": self.name,
                                "org.opencontainers.image.ref.name": self.tag}}


GROUP_MIN = 1 << 20   # shared layers this big put images into the same docker load


def group_units(images):
    """Group images that share sizeable layers, so each group is loaded in one
    docker load (parallel loads of a big shared layer contend on containerd's
    ingest locks).  Tiny shared layers, such as BuildKit's 32-byte empty layer,
    are ignored here so they cannot chain unrelated images into one load."""
    units = []
    for img in images:
        layers = {d for d, _ in img.layers}
        big = {d for d, size in img.layers if size >= GROUP_MIN}
        hits = [u for u in units if u["big"] & big]
        if not hits:
            units.append({"images": [img], "layers": set(layers), "big": big})
            continue
        keep = hits[0]
        keep["images"].append(img)
        keep["layers"] |= layers
        keep["big"] |= big
        for u in hits[1:]:
            keep["images"] += u["images"]
            keep["layers"] |= u["layers"]
            keep["big"] |= u["big"]
            units.remove(u)
    return units


class Fetcher:
    def __init__(self, base, workers, chunk, outdir):
        self.base, self.workers, self.chunk = base, workers, chunk
        self.http = Pinned(urlsplit(base).netloc)
        self.blobdir = os.path.join(outdir, "blobs", "sha256")
        os.makedirs(self.blobdir, exist_ok=True)
        self.done_bytes = 0
        self.redials = 0
        self.lock = threading.Lock()
        self.verify_locks = {}

    def put_blob(self, digest, data):
        with open(os.path.join(self.blobdir, digest.split(":", 1)[1]), "wb") as f:
            f.write(data)

    def manifest(self, repo, ref, arch):
        url = f"{self.base}/v2/{repo}/manifests/{ref}"
        body, ctype = self.http.get_small(url, ACCEPT)
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        if ref.startswith("sha256:") and ref != digest:
            raise SystemExit(f"pfetch: manifest digest mismatch for {repo}@{ref}")
        doc = json.loads(body)
        mt = doc.get("mediaType", ctype)
        if "index" in mt or "list" in mt:
            for m in doc["manifests"]:
                p = m.get("platform", {})
                if p.get("os") == "linux" and p.get("architecture") == arch:
                    return self.manifest(repo, m["digest"], arch)
            raise SystemExit(f"pfetch: {repo}@{ref} has no linux/{arch} manifest")
        self.put_blob(digest, body)
        return digest, mt, len(body), doc

    def fetch_chunk(self, repo, digest, start, end, fd):
        url = f"{self.base}/v2/{repo}/blobs/{digest}"
        for attempt in range(1, MAX_TRIES + 1):
            pos = start
            try:
                conn, resp = self.http.open(url, {"Range": f"bytes={start}-{end}"})
                if resp.status not in (200, 206):
                    resp.read()
                    conn.close()
                    raise IOError(f"HTTP {resp.status}")
                if resp.status == 200 and start != 0:
                    raise IOError("range ignored")
                win_t, win_b = time.monotonic(), 0
                while pos <= end:
                    buf = resp.read(min(1 << 16, end - pos + 1))
                    if not buf:
                        raise IOError("short read")
                    os.pwrite(fd, buf, pos)
                    pos += len(buf)
                    win_b += len(buf)
                    with self.lock:
                        self.done_bytes += len(buf)
                    now = time.monotonic()
                    if now - win_t >= SPEED_WINDOW:
                        if win_b / (now - win_t) < SPEED_FLOOR and pos <= end:
                            raise IOError("slow connection")
                        win_t, win_b = now, 0
                conn.close()
                return
            except (OSError, http.client.HTTPException):
                with self.lock:
                    self.done_bytes -= pos - start
                    self.redials += 1
                try:
                    conn.close()
                except Exception:
                    pass
                time.sleep(min(0.2 * attempt, 2))
        raise SystemExit(f"pfetch: giving up on {digest[:19]} bytes {start}-{end}")

    def path(self, digest):
        return os.path.join(self.blobdir, digest.split(":", 1)[1])

    def verify(self, digest):
        """Hash a downloaded layer and move it into place (manifests and configs
        are checked when fetched and are already in place).  A small layer can be
        shared by two loads, so each digest is verified under its own lock."""
        with self.lock:
            lock = self.verify_locks.setdefault(digest, threading.Lock())
        with lock:
            path = self.path(digest)
            if os.path.exists(path):
                return
            h = hashlib.sha256()
            with open(path + ".part", "rb") as fh:
                for buf in iter(lambda: fh.read(1 << 20), b""):
                    h.update(buf)
            if "sha256:" + h.hexdigest() != digest:
                raise RuntimeError(f"sha256 mismatch for {digest}")
            os.replace(path + ".part", path)

    def load_unit(self, unit, arch):
        """Verify a group of images and stream it into `docker load` as an OCI layout."""
        t0 = time.monotonic()
        digests = []
        for img in unit["images"]:
            for d in img.blobs():
                if d not in digests:
                    digests.append(d)
        for d in digests:
            self.verify(d)
        index = json.dumps({"schemaVersion": 2,
                            "mediaType": "application/vnd.oci.image.index.v1+json",
                            "manifests": [img.entry(arch) for img in unit["images"]]})
        proc = subprocess.Popen(["docker", "load"], stdin=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=proc.stdin, mode="w|") as tar:
                for name, data in (("oci-layout", b'{"imageLayoutVersion":"1.0.0"}'),
                                   ("index.json", index.encode())):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
                for name in ("blobs", "blobs/sha256"):
                    info = tarfile.TarInfo(name)
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    tar.addfile(info)
                for d in digests:
                    tar.add(self.path(d), arcname="blobs/sha256/" + d.split(":", 1)[1])
            proc.stdin.close()
        except BrokenPipeError:
            pass
        names = ", ".join(img.name.split("/", 1)[-1] for img in unit["images"])
        if proc.wait():
            raise RuntimeError(f"docker load failed for {names}")
        log(f"pfetch: loaded {names} in {time.monotonic() - t0:.1f}s")

    def run(self, units, arch, load=True, loaders=3):
        """Download every unit's layers in unit order (one unit after another, each
        over all connections), loading each unit as soon as its layers are complete."""
        jobs, remaining, fds, sizes = [], {}, {}, {}
        for u in units:
            u["pending"], u["started"] = set(u["layers"]), False
            for img in u["images"]:
                for digest, size in sorted(img.layers, key=lambda x: -x[1]):
                    if digest in sizes:
                        continue
                    sizes[digest] = size
                    fd = os.open(self.path(digest) + ".part",
                                 os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
                    os.ftruncate(fd, size)
                    fds[digest] = fd
                    starts = range(0, size, self.chunk)
                    remaining[digest] = len(starts)
                    for start in starts:
                        jobs.append((img.repo, digest, start,
                                     min(start + self.chunk, size) - 1, fd))
        total = sum(sizes.values())
        t0, stop = time.monotonic(), threading.Event()

        def progress():
            while not stop.wait(2):
                with self.lock:
                    got = self.done_bytes
                el = time.monotonic() - t0
                log(f"  {got / 1e6:7.1f} / {total / 1e6:.1f} MB  {got / el / 1e6:5.1f} MB/s"
                    f"  redials={self.redials}")

        threading.Thread(target=progress, daemon=True).start()
        pool = ThreadPoolExecutor(self.workers)
        loader = ThreadPoolExecutor(loaders)
        loads = []

        def blob_done(digest):
            os.close(fds.pop(digest))
            for u in units:
                u["pending"].discard(digest)
                if load and not u["pending"] and not u["started"]:
                    u["started"] = True
                    loads.append(loader.submit(self.load_unit, u, arch))

        try:
            # ThreadPoolExecutor works through submissions in order, so the
            # first unit's chunks get every connection until they are done.
            futures = {pool.submit(self.fetch_chunk, *j): j[1] for j in jobs}
            for digest in [d for d, n in remaining.items() if n == 0]:
                blob_done(digest)
            for f in as_completed(futures):
                f.result()
                digest = futures[f]
                remaining[digest] -= 1
                if remaining[digest] == 0:
                    blob_done(digest)
                for lf in loads:
                    if lf.done() and lf.exception():
                        raise lf.exception()
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            loader.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            stop.set()
        pool.shutdown()
        el = time.monotonic() - t0
        log(f"pfetch: downloaded {total / 1e6:.1f} MB in {el:.1f}s "
            f"({total / el / 1e6:.1f} MB/s, {self.workers} connections, "
            f"{self.redials} redials)")

        if any(not lf.done() for lf in loads):
            log("pfetch: loading images into docker")
        try:
            for lf in loads:
                lf.result()
        finally:
            loader.shutdown(cancel_futures=True)
        if not load:
            for digest in sizes:
                self.verify(digest)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-j", "--workers", type=int, default=16)
    ap.add_argument("-c", "--chunk-mb", type=int, default=8)
    ap.add_argument("-k", "--keep", action="store_true", help="keep the OCI layout")
    ap.add_argument("--no-load", action="store_true")
    ap.add_argument("--dir", default="/tmp/pfetch")
    ap.add_argument("--mirror", help="override the mirror from docker info")
    ap.add_argument("--arch", help="override the host architecture")
    ap.add_argument("images", nargs="+")
    a = ap.parse_args()

    t0 = time.monotonic()
    base = (a.mirror or mirror_url()).rstrip("/")
    arch = a.arch or host_platform()
    shutil.rmtree(a.dir, ignore_errors=True)
    f = Fetcher(base, a.workers, a.chunk_mb << 20, a.dir)
    log(f"pfetch: mirror {base} ({f.http.ip}), linux/{arch}")

    images = []
    for ref in a.images:
        repo, tag, digest, name = parse_ref(ref)
        mdig, mtype, msize, man = f.manifest(repo, digest or tag, arch)
        cdig = man["config"]["digest"]
        cfg = f.http.get_small(f"{base}/v2/{repo}/blobs/{cdig}")[0]
        if "sha256:" + hashlib.sha256(cfg).hexdigest() != cdig:
            raise SystemExit(f"pfetch: config digest mismatch for {name}")
        f.put_blob(cdig, cfg)
        images.append(Image(repo, name, tag, mdig, mtype, msize, cdig,
                            [(l["digest"], l["size"]) for l in man["layers"]]))
        log(f"pfetch: {name} -> {mdig[:19]} ({len(man['layers'])} layers)")

    images.sort(key=lambda img: -img.size)
    try:
        f.run(group_units(images), arch, load=not a.no_load)
        if a.no_load:
            with open(os.path.join(a.dir, "oci-layout"), "w") as fh:
                json.dump({"imageLayoutVersion": "1.0.0"}, fh)
            with open(os.path.join(a.dir, "index.json"), "w") as fh:
                json.dump({"schemaVersion": 2,
                           "mediaType": "application/vnd.oci.image.index.v1+json",
                           "manifests": [img.entry(arch) for img in images]}, fh)
    except (OSError, RuntimeError) as e:
        raise SystemExit(f"pfetch: {e}")
    finally:
        if not a.keep:
            shutil.rmtree(a.dir, ignore_errors=True)
    log(f"pfetch: total {time.monotonic() - t0:.1f}s")


if __name__ == "__main__":
    main()
