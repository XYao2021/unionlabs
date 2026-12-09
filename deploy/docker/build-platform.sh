#!/usr/bin/env bash
# build-platform.sh — build the platform-faithful unionlabs image and export the tar.
#   ./build-platform.sh                   # P2P over USRP          -> unionlabs-platform
#   TAILNET_KEY_FILE=... ./build-platform.sh --lora
#                                         # + LoRa Gateway app     -> unionlabs-platform-lora
#   ./build-platform.sh [--lora] --native # local-arch quick look, no export
#
# TWO IMAGES, ONE Dockerfile (LORA_GATEWAY build arg). The P2P image has no Tailscale,
# no tailnet key and no LoRa Gateway icon; --lora adds them. They share every heavy
# layer, so building both costs little more than building one.
#
# THE EXPORT FORMAT IS LOAD-BEARING. Two independent things can make an image the
# testbed refuses to run, and each cost a day to find. Both are settled here; the
# script re-checks the finished tar and refuses to claim success if either regresses.
#
#   1. NO BUILD ATTESTATIONS.  buildx attaches a provenance attestation by default.
#      It rides along in the index as an extra manifest at `platform: unknown/unknown`,
#      and a containerd-based node will not create a container from an index carrying
#      it. Hence --provenance=false --sbom=false.
#
#   2. OCI MEDIA TYPES, NOT DOCKER SCHEMA2.  The testbed's ingestion path is
#      OCI-native: it accepts an archive whose manifest/config/layers are
#      application/vnd.oci.* and rejects the vnd.docker.* schema2 flavour. The two
#      archives are otherwise identical -- same 18 layers, same 20 blobs, same
#      layout version, same manifest.json -- so the difference is invisible unless
#      you read the media types, which is exactly how an image that "built fine"
#      failed to start.
#      buildx's docker exporter emits SCHEMA2 unless told otherwise, so the
#      `oci-mediatypes=true` below is doing real work: drop it and the image builds,
#      exports, loads locally, and then will not run on the testbed. `type=oci`
#      also yields OCI types but omits the manifest.json compat entry that
#      `docker load` needs, hence type=docker + oci-mediatypes rather than type=oci.
#
# A good export: index.json holds ONE manifest, application/vnd.oci.image.manifest.v1+json,
# with no unknown/unknown entry, over application/vnd.oci.image.layer.v1.tar+gzip layers.
set -euo pipefail
cd "$(dirname "$0")/.."
EXPORT=1; NATIVE=0; LORA=0
for arg in "$@"; do
  case "$arg" in
    --native) NATIVE=1; EXPORT=0 ;;
    --lora)   LORA=1 ;;
    *) echo "unknown option '$arg' (--lora, --native)" >&2; exit 2 ;;
  esac
done
if [ "$LORA" = 1 ]; then IMAGE="${IMAGE:-unionlabs-platform-lora}"
else IMAGE="${IMAGE:-unionlabs-platform}"; fi
echo ">> image: $IMAGE ($([ "$LORA" = 1 ] && echo 'P2P + LoRa Gateway' || echo 'P2P over USRP, no LoRa Gateway'))"
REPO_URL="${UNIONLABS_REPO:-https://github.com/XYao2021/unionlabs.git}"
SLUG="$(sed -E 's#^https://github.com/##; s#\.git$##' <<<"$REPO_URL")"
REF="${UNIONLABS_REF:-main}"

# --provenance/--sbom are buildx flags; they are what keeps rule 1 above true.
COMMON=(--provenance=false --sbom=false
        -f Dockerfile.platform
        --build-arg "UNIONLABS_REPO=$REPO_URL" --build-arg "UNIONLABS_REF=$REF"
        --build-arg "UNIONLABS_REFS_URL=https://api.github.com/repos/${SLUG}/git/refs/heads/${REF}"
        --build-arg "LORA_GATEWAY=$LORA"
        -t "$IMAGE")

# The tailnet key for the LoRa gateway (deploy/workspace/lora-tailnet.sh). Passed as a
# build SECRET, never a build arg, so it is not in the image history or in git. Point
# TAILNET_KEY_FILE at a file holding the OAuth client secret; unset = sessions do not
# join the tailnet. LORA_GATEWAY_URL overrides where the launcher points.
if [ "$LORA" != 1 ]; then
  [ -n "${TAILNET_KEY_FILE:-}" ] && echo ">> TAILNET_KEY_FILE ignored: the P2P image has no LoRa Gateway (use --lora)"
  TAILNET_KEY_FILE=""
fi
if [ "$LORA" != 1 ]; then :
elif [ -n "${TAILNET_KEY_FILE:-}" ]; then
  [ -s "$TAILNET_KEY_FILE" ] || { echo "TAILNET_KEY_FILE=$TAILNET_KEY_FILE is empty or missing" >&2; exit 1; }
  case "$(head -c 6 "$TAILNET_KEY_FILE")" in
    tskey-) ;;
    *) echo "TAILNET_KEY_FILE does not start with tskey- -- is it the client secret?" >&2; exit 1 ;;
  esac
  COMMON+=(--secret "id=tailnet_key,src=$TAILNET_KEY_FILE")
  # BuildKit's cache ignores a secret's content; this fingerprint makes a new key a new
  # layer (see Dockerfile.platform). Irreversible for a random secret.
  COMMON+=(--build-arg "TAILNET_KEY_ID=$(shasum -a 256 "$TAILNET_KEY_FILE" | cut -c1-12)")
  echo ">> tailnet key: from $TAILNET_KEY_FILE (build secret)"
else
  echo ">> tailnet key: none -- sessions will not join the tailnet (set TAILNET_KEY_FILE)"
fi
[ "$LORA" = 1 ] && [ -n "${LORA_GATEWAY_URL:-}" ] && COMMON+=(--build-arg "LORA_GATEWAY_URL=$LORA_GATEWAY_URL")

if [ "$NATIVE" = 1 ]; then
  docker buildx build --load "${COMMON[@]}" .
  exit 0
fi

OUT="$(cd .. && pwd)/results/images/${IMAGE}-amd64.tar"
# Remove first: an export that rewrites the file in place keeps its original
# creation date on macOS, so a fresh tar looks stale in a file picker and invites
# uploading the wrong one.
rm -f "$OUT"
echo ">> building linux/amd64 -> $OUT (OCI media types, no attestations)"
docker buildx build --platform linux/amd64 \
  --output "type=docker,oci-mediatypes=true,dest=$OUT" "${COMMON[@]}" .
echo ">> wrote $OUT ($(du -h "$OUT" | cut -f1))"

# Load the SAME tar back, so anything verified locally is verified against exactly
# what the testbed will receive.
echo ">> loading $OUT into the local daemon for verification"
docker load -i "$OUT" >/dev/null && echo ">> loaded ${IMAGE}:latest"

# ── prove the shape before anyone uploads it ─────────────────────────────────
python3 - "$OUT" <<'PY'
import json, sys, tarfile
path = sys.argv[1]
bad, note = [], []
with tarfile.open(path) as t:
    names = t.getnames()
    idx = json.load(t.extractfile("index.json"))
    ms = idx.get("manifests", [])
    if len(ms) != 1:
        bad.append(f"index.json holds {len(ms)} manifests, want exactly 1")
    for m in ms:
        plat = m.get("platform") or {}
        if plat.get("architecture") == "unknown" or plat.get("os") == "unknown":
            bad.append("an attestation manifest (platform unknown/unknown) is present")
        mt = m.get("mediaType", "")
        if "vnd.oci.image" not in mt:
            bad.append(f"manifest mediaType is {mt}, want an OCI type")
        else:
            note.append(f"manifest {mt}")
        d = m.get("digest", "").split(":")[-1]
        blob = f"blobs/sha256/{d}"
        if blob in names:
            im = json.load(t.extractfile(blob))
            cmt = im.get("config", {}).get("mediaType", "")
            if "vnd.oci.image" not in cmt:
                bad.append(f"config mediaType is {cmt}, want an OCI type")
            lts = {l.get("mediaType", "") for l in im.get("layers", [])}
            for lt in lts:
                if "vnd.oci.image.layer" not in lt:
                    bad.append(f"layer mediaType is {lt}, want an OCI type")
            note.append(f"{len(im.get('layers', []))} layers {'/'.join(sorted(lts))}")
    if "manifest.json" not in names:
        bad.append("no manifest.json compat entry (docker load will not read this)")
if bad:
    print(">> EXPORT SHAPE IS WRONG — do NOT upload this tar:")
    for b in bad:
        print(f"     - {b}")
    print(">>   see the header of build-platform.sh for what the shape must be")
    sys.exit(1)
print(">> export shape OK: " + "; ".join(note) + "; manifest.json present; no attestation")
PY
echo ">> sha256: $(shasum -a 256 "$OUT" | cut -d' ' -f1)"
