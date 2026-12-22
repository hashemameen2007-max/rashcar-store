# rashcar-store files 1
"""Puts one uploaded app into the store.

The admin page can't hand a big file to GitHub's releases straight from a browser, so it uploads it in small pieces to a
branch of a second repository. This script (run by GitHub, for free) joins the pieces, checks the result, makes a release
of it and writes it into catalog.json, which is what the cars read.
"""
import glob
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

REPO = os.environ["GITHUB_REPOSITORY"]
API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
TOKEN = os.environ["GH_TOKEN"]
JOB, FROM = os.environ["JOB"], os.environ["FROM"]
MAX = 300 * 1024 * 1024
BLOCK = 4 * 1024 * 1024  # the launcher knows this size too


def stop(why):
    print("::error::" + why)
    sys.exit(1)


def run(*cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, check=True, stdout=subprocess.PIPE).stdout.decode("utf-8", "replace")


def api(method, path, body=None, data=None, length=None, kind=None, repo=REPO, raw=False):
    url = path if "://" in path else API + "/repos/" + repo + path
    head = {"Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
            "User-Agent": "rashcar-store"}
    if body is not None:
        data = json.dumps(body).encode()
    if length is not None:
        head["Content-Length"] = str(length)
    head["Content-Type"] = kind or "application/json"
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=head, method=method), timeout=600) as r:
        out = r.read()
    return out if raw else json.loads(out) if out else None


def piece(repo, sha, path):
    """One uploaded piece into a file; its name is the fingerprint of what's in it."""
    for n in range(6):
        try:
            if n % 2:  # the other way to the same bytes
                u = "https://raw.githubusercontent.com/%s/%s/%s" % (repo, JOB, os.path.basename(path))
                with urllib.request.urlopen(u, timeout=300) as i:
                    b = i.read()
            else:
                b = api("GET", "/git/blobs/" + sha, repo=repo, raw=True)
            if hashlib.sha1(b"blob %d\0" % len(b) + b).hexdigest() != sha:
                raise OSError("damaged on the way")
            with open(path, "wb") as f:
                f.write(b)
            return
        except (urllib.error.URLError, OSError) as e:
            print("piece:", e)
            if n == 5:
                raise
            time.sleep(3 * (n + 1))


def badging(apk):
    """What Android's own tool says about the app, when it is there."""
    tools = sorted(glob.glob(os.path.join(os.environ.get("ANDROID_HOME", "/usr/local/lib/android/sdk"), "build-tools", "*", "aapt")))
    if not tools:
        return {}
    r = subprocess.run([tools[-1], "dump", "badging", apk], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    t = r.stdout.decode("utf-8", "replace")
    m = re.search(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", t, re.M)
    if not m:
        return {}
    out = {"id": m.group(1), "versionCode": int(m.group(2)), "versionName": m.group(3)}
    m = re.search(r"^(?:sdkVersion|minSdkVersion):'(\d+)'", t, re.M)
    if m:
        out["minSdk"] = int(m.group(1))
    return out


def blocks(path):
    """A short fingerprint of every 4 MB, so that a car can mend a download instead of starting over."""
    out = []
    with open(path, "rb") as f:
        while True:
            b = f.read(BLOCK)
            if not b:
                return "".join(out)
            out.append(hashlib.sha256(b).hexdigest()[:16])


def main():
    if not re.fullmatch(r"upload-[0-9a-z]{6,40}", JOB) or not re.fullmatch(r"rashcar-store-files-\d{1,4}", FROM):
        stop("bad upload name")
    owner = REPO.split("/")[0]
    here = os.getcwd()
    inbox = os.path.join(os.path.dirname(here), "inbox-" + JOB)
    shutil.rmtree(inbox, ignore_errors=True)
    os.makedirs(inbox)
    box = owner + "/" + FROM
    try:
        tree = api("GET", "/git/trees/" + JOB, repo=box)["tree"]
    except urllib.error.HTTPError as e:
        stop("the upload isn't there any more (%d)" % e.code)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda t: piece(box, t["sha"], os.path.join(inbox, os.path.basename(t["path"]))), [t for t in tree if t["type"] == "blob"]))
    with open(os.path.join(inbox, "job.json"), encoding="utf-8") as f:
        job = json.load(f)

    # ---- one file again
    apk = os.path.join(inbox, "app.apk")
    sha = hashlib.sha256()
    size = 0
    with open(apk, "wb") as out:
        for i in range(int(job["parts"])):
            with open(os.path.join(inbox, "part-%04d" % i), "rb") as p:
                while True:
                    b = p.read(1 << 20)
                    if not b:
                        break
                    out.write(b)
                    sha.update(b)
                    size += len(b)
    if size != int(job["size"]) or size > MAX:
        stop("size is %d, not %s" % (size, job["size"]))
    try:
        with zipfile.ZipFile(apk) as z:
            z.getinfo("AndroidManifest.xml")
    except Exception:
        stop("this isn't an APK")
    app = {k: job.get(k) for k in ("id", "name", "desc", "category", "versionCode", "versionName", "minSdk", "abis", "featured", "hidden")}
    app.update(badging(apk))
    if not re.fullmatch(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+", app["id"] or ""):
        stop("bad package name")
    app.update(size=size, sha256=sha.hexdigest(), blocks=blocks(apk), job=JOB, date=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    print("%s %s (%s), %d bytes" % (app["id"], app["versionName"], app["versionCode"], size))

    # ---- the release that holds it
    tag = "app-%s-%s-%s" % (app["id"], app["versionCode"], JOB[7:])
    name = "%s-%s.apk" % (app["id"], re.sub(r"[^A-Za-z0-9._-]+", "_", str(app["versionName"] or app["versionCode"])).strip("._") or "app")
    try:  # a second run of the same job
        api("DELETE", "/releases/%d" % api("GET", "/releases/tags/" + urllib.parse.quote(tag))["id"])
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    rel = api("POST", "/releases", {"tag_name": tag, "target_commitish": "main", "name": "%s %s" % (app["name"], app["versionName"]), "body": app["desc"] or ""})
    up = rel["upload_url"].split("{")[0] + "?name=" + urllib.parse.quote(name)
    for n in range(4):
        try:
            with open(apk, "rb") as f:
                asset = api("POST", up, data=f, length=size, kind="application/vnd.android.package-archive")
            break
        except (urllib.error.URLError, OSError) as e:
            print("upload:", e)
            if n == 3:
                stop("the release didn't take the file")
            time.sleep(5 * (n + 1))
            for a in api("GET", "/releases/%d" % rel["id"]).get("assets", []):  # half a file
                api("DELETE", "/releases/assets/%d" % a["id"])
    if asset["size"] != size:
        stop("the release holds %d bytes" % asset["size"])
    app["url"] = asset["browser_download_url"]

    # ---- the list; somebody else may be changing it at the same moment
    icon = "icons/%s-%s.png" % (app["id"], JOB[7:])
    has_icon = os.path.exists(os.path.join(inbox, "icon.png"))
    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    for n in range(25):
        run("git", "fetch", "--quiet", "--depth", "1", "origin", "main")
        run("git", "reset", "--quiet", "--hard", "FETCH_HEAD")
        with open("catalog.json", encoding="utf-8") as f:
            cat = json.load(f)
        apps = cat.setdefault("apps", [])
        old = next((a for a in apps if a["id"] == app["id"]), None)
        new = dict(app)
        if has_icon:
            os.makedirs("icons", exist_ok=True)
            for i in glob.glob("icons/%s-*.png" % app["id"]):
                os.remove(i)
            shutil.copy(os.path.join(inbox, "icon.png"), icon)
            new["icon"] = icon
        else:
            new["icon"] = (old or {}).get("icon", "")
        if old:
            apps[apps.index(old)] = new
        else:
            apps.append(new)
        num = int(FROM.rsplit("-", 1)[1])
        was = cat.get("inbox") or {}
        cat["inbox"] = {"n": num, "bytes": (was.get("bytes", 0) if was.get("n") == num else 0) + size}
        cat["updated"] = app["date"]
        with open("catalog.json", "w", encoding="utf-8", newline="\n") as f:
            json.dump(cat, f, ensure_ascii=False, indent=1)
        run("git", "add", "-A", "catalog.json", "icons") if os.path.isdir("icons") else run("git", "add", "catalog.json")
        run("git", "commit", "--quiet", "-m", "%s %s" % (app["id"], app["versionName"]))
        if subprocess.run(["git", "push", "--quiet", "origin", "HEAD:main"]).returncode == 0:
            break
        if n == 24:
            stop("couldn't write the list")
        time.sleep(random.uniform(1, 3 + n / 3))
    print("in the store:", app["url"])

    # ---- keep the version before it (a car may be in the middle of it), drop the older ones
    try:
        mine = [r for page in (1, 2, 3) for r in api("GET", "/releases?per_page=100&page=%d" % page) if r["tag_name"].startswith("app-%s-" % app["id"])]
        mine.sort(key=lambda r: r["id"], reverse=True)
        for r in [r for r in mine if r["id"] != rel["id"]][1:]:
            api("DELETE", "/releases/%d" % r["id"])
            api("DELETE", "/git/refs/tags/" + urllib.parse.quote(r["tag_name"]))
    except Exception as e:  # only tidying up
        print("old versions:", e)


main()
