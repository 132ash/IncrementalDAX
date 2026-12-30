#!/bin/bash
# Run unprivileged. Only dependency source and the compiler belong in this layer.
set -euo pipefail
cd "$(dirname "$0")/../../../.."
regctl=$PWD/IDAX_sandbox/build/inputs/regctl-linux-amd64
base='localhost:15000/pilot/build-cython-ext@sha256:7c1175dcfed55863ed5c7ff3ab240c598bad3b3db47110909a0f9029da62a725'
repo=localhost:15000/opt17/ruff
rev=b243840e4b4980fed84f75bcddf3e5c68e00378a
mkdir -p "$1"
cd "$1"
fetch_input() {
    if [[ ! -f "$1" ]]; then curl -fsSL --retry 2 "$2" -o "$1"; fi
}
fetch_input ruff.tar.gz "https://codeload.github.com/astral-sh/ruff/tar.gz/$rev"
for pkg in cargo rustc rust-std; do
    file="$pkg-1.72.1-x86_64-unknown-linux-gnu.tar.xz"
    fetch_input "$file" "https://static.rust-lang.org/dist/$file"
done
sha256sum -c - <<'HASH'
64eb3dbc8aa1c2ee2e5f12cb4fd0a714219ffec9f503f7bbaac4c92d68017ad7  cargo-1.72.1-x86_64-unknown-linux-gnu.tar.xz
35d7f3099c801fc0899453318a538ec55b9a4641279943479912d7784236338b  rust-std-1.72.1-x86_64-unknown-linux-gnu.tar.xz
df30342d3cc16c9688b6121301397489f2f07c2c8cbd074c74857cc70e61281b  rustc-1.72.1-x86_64-unknown-linux-gnu.tar.xz
d2d67d050779d9b096c13cba3f53d59b8a5efdc315ea12488f8ce596e3eba053  ruff.tar.gz
HASH
layer=$(mktemp -d -p "$PWD")
mkdir -p "$layer"/{opt/rust,testbed}
tar xzf ruff.tar.gz --strip-components=1 -C "$layer/testbed"
for pkg in rustc cargo rust-std; do
    dir=$pkg-1.72.1-x86_64-unknown-linux-gnu
    tar xf "$dir.tar.xz"
    for path in "$dir"/"$pkg"*/{bin,lib}; do
        if [[ -d "$path" ]]; then cp -a "$path" "$layer/opt/rust/"; fi
    done
done
"$layer/opt/rust/bin/rustc" --version
export CARGO_HOME="$PWD/cargo"
( cd "$layer/testbed"
  cargo vendor --locked ../vendor 2>../vendor.log | sed 's#\.\./vendor#/vendor#' >>.cargo/config.toml
  test ! -e target
  git init -q
  git -c core.autocrlf=false add -f .
  GIT_AUTHOR_DATE='2023-10-12T00:00Z' GIT_COMMITTER_DATE='2023-10-12T00:00Z' \
    git -c user.name=source -c user.email=source@localhost commit -qm "$rev"
  rm .git/index
  git read-tree HEAD
)
tar --sort=name --mtime=@0 --numeric-owner --owner=0 --group=0 -C "$layer" -cf - opt testbed vendor | pigz -n -3 > ruff.layer.gz
skopeo copy --src-tls-verify=false --dest-tls-verify=false --preserve-digests docker://"$base" docker://"$repo:base"
python3 - "$repo" "$regctl" <<'PY'
import gzip, hashlib, json, subprocess, sys
repo, exe = sys.argv[1:]
def reg(*args, **kw):
    return subprocess.check_output([exe, '--host', 'reg=localhost:15000,tls=disabled', *args], **kw)
def sha(stream):
    with stream:
        return 'sha256:' + hashlib.file_digest(stream,'sha256').hexdigest()
manifest = json.loads(reg('manifest','get',repo+':base','--format','raw-body'))
cfg = json.loads(reg('blob','get',repo,manifest['config']['digest']))
cfg['rootfs']['diff_ids'].append(sha(gzip.open('ruff.layer.gz')))
cfg['history'].append({'created_by':'COPY locked ruff checkout, rustc and cargo vendor'})
open('config.json','w').write(json.dumps(cfg,sort_keys=True))
manifest['layers'].append(dict(mediaType=manifest['layers'][0]['mediaType']))
for file, item in [('config.json',manifest['config']),('ruff.layer.gz',manifest['layers'][-1])]:
    digest = sha(open(file,'rb'))
    with open(file,'rb') as f:
        item.update(size=f.seek(0,2),digest=digest)
        f.seek(0)
        reg('blob','put',repo,'--digest',digest,stdin=f)
data = json.dumps(manifest,sort_keys=True).encode()
tag = repo + ':r' + hashlib.sha256(data).hexdigest()[:16]
reg('manifest','put',tag,'--content-type',manifest['mediaType'],input=data)
print(repo + '@sha256:' + hashlib.sha256(data).hexdigest())
PY
