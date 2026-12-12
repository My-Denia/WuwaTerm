#!/usr/bin/env bash
# Build a local-source Core bundle: exact Git archive -> plain docker build
# (no tag, --iidfile, daemon default builder) -> nameless image save -> seal.
#
# This never holds or inherits the deployment lock FD9 and never uses a
# BuildKit container driver. The only container it creates is the scratch
# kernel-wheel export, which is never started. The result is a sealed delivery
# attempt; nothing is registered or deployed here.
set -euo pipefail
exec 9>&-
if [ -e /proc/self/fd/9 ]; then
    echo "build-delivery: file descriptor 9 is still open" >&2
    exit 2
fi

usage() {
    echo "usage: build-delivery.sh --product api --source REPO --out DELIVERY_ROOT [--commit REV] [--tag NAME]" >&2
    exit 2
}

product="" source="" out="" rev="HEAD" tag=""
while [ $# -gt 0 ]; do
    case "$1" in
        --product) product="${2-}"; shift 2 ;;
        --source) source="${2-}"; shift 2 ;;
        --out) out="${2-}"; shift 2 ;;
        --commit) rev="${2-}"; shift 2 ;;
        --tag) tag="${2-}"; shift 2 ;;
        *) usage ;;
    esac
done
[ "$product" = "api" ] || usage
[ -n "$source" ] && [ -n "$out" ] || usage

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
tool="$script_dir/component_artifact.py"
python="${PYTHON:-python3}"
script_sha="$(sha256sum "${BASH_SOURCE[0]}" | cut -d' ' -f1)"

# A container-driver builder would start a BuildKit container; refuse it.
# When the daemon's own docker driver answers, BuildKit IS the builder, so it is
# also the case that needs the attestation flags below.
buildkit=0
if docker buildx version >/dev/null 2>&1; then
    buildx_info="$(docker buildx inspect)"
    driver="$(printf '%s\n' "$buildx_info" | awk -F': *' '$1=="Driver" && !seen {print $2; seen=1}')"
    if [ "$driver" != "docker" ]; then
        echo "build-delivery: the current builder driver is '$driver'; only the daemon's docker driver is allowed" >&2
        exit 2
    fi
    buildkit=1
fi

# BuildKit adds provenance/SBOM attestations by default. The saved archive
# would then be an image index with extra annotated manifests, which the
# verifier refuses. Disable them where BuildKit is in use, exactly as
# WuwaTerm-Telegram's builder does; the classic builder has no such flags and
# emits a single manifest.
attestation_args=()
if [ "$buildkit" -eq 1 ]; then
    attestation_args=(--provenance=false --sbom=false)
fi

commit="$(git -C "$source" rev-parse --verify "$rev^{commit}")"
tree="$(git -C "$source" rev-parse --verify "$commit^{tree}")"
tag_args=()
if [ -n "$tag" ]; then
    tag_object="$(git -C "$source" rev-parse --verify "refs/tags/$tag")"
    if [ "$(git -C "$source" rev-parse --verify "refs/tags/$tag^{commit}")" != "$commit" ]; then
        echo "build-delivery: tag $tag does not peel to $commit" >&2
        exit 2
    fi
    tag_args=(--tag-object "$tag_object")
fi

attempt_id="$(date -u +%Y%m%dT%H%M%SZ)-$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
mkdir -p "$out"
"$python" -I -B "$tool" begin --delivery "$out" --id "$attempt_id" --product wuwaterm-api >/dev/null
attempt="$out/attempts/$attempt_id"
echo "build-delivery: attempt $attempt_id" >&2

git -C "$source" archive --format=tar -o "$attempt/inputs/source.tar" "$commit"
tar -C "$attempt/context" -xf "$attempt/inputs/source.tar"

base_args=()
stages=" "
while read -r keyword ref as name _; do
    [ "${keyword^^}" = "FROM" ] || continue
    lower="${ref,,}"
    [ "$lower" = "scratch" ] && continue
    if [[ "$stages" != *" $lower "* ]] && [[ " ${base_args[*]-} " != *"--base-image $ref="* ]]; then
        digest="$(docker image inspect --format '{{.Id}}' "$ref")"
        base_args+=(--base-image "$ref=$digest")
    fi
    if [ "${as^^}" = "AS" ] && [ -n "$name" ]; then
        stages="$stages${name,,} "
    fi
done < "$attempt/context/deploy/Dockerfile"

docker build "${attestation_args[@]}" --pull=false --force-rm --target runtime --platform linux/amd64 \
    --build-arg "SOURCE_COMMIT=$commit" \
    --iidfile "$attempt/state/iid" \
    --file "$attempt/context/deploy/Dockerfile" "$attempt/context" </dev/null >&2
iid="$(cat "$attempt/state/iid")"

docker image save -o "$attempt/bundle/image.oci.tar" "$iid"


# Export the native kernel wheel from the same Docker stage the runtime image
# installs, so the sealed wheel and the image bytes come from one build.
# The scratch kernel-wheel stage holds only the wheel. Export it through a
# temporary image and container, so the classic builder works too.
mkdir -p "$attempt/inputs/wheels"
kernel_iid_file="$attempt/state/kernel-iid"
kernel_image=""
kernel_container=""
cleanup_kernel_export() {
    if [ -n "$kernel_container" ]; then docker rm "$kernel_container" >/dev/null 2>&1 || true; fi
    if [ -n "$kernel_image" ]; then docker rmi "$kernel_image" >/dev/null 2>&1 || true; fi
}
trap cleanup_kernel_export EXIT
docker build "${attestation_args[@]}" --pull=false --force-rm --target kernel-wheel --platform linux/amd64 \
    --build-arg "SOURCE_COMMIT=$commit" \
    --iidfile "$kernel_iid_file" \
    --file "$attempt/context/deploy/Dockerfile" "$attempt/context" </dev/null >&2
kernel_image="$(cat "$kernel_iid_file")"
# The scratch stage has no command of its own; this argument is never run.
# The container is only created, never started.
kernel_container="$(docker create "$kernel_image" kernel-wheel)"
docker cp "$kernel_container:/wheels/." "$attempt/inputs/wheels/" >/dev/null
kernel_wheel="$(ls "$attempt/inputs/wheels"/*.whl)"
[ -f "$kernel_wheel" ] || { echo "build-delivery: exported wheel is missing" >&2; exit 2; }
# Deterministic cleanup before sealing; the EXIT trap still covers failures.
cleanup_kernel_export
trap - EXIT

exec "$python" -I -B "$tool" seal --delivery "$out" --id "$attempt_id" --product wuwaterm-api \
    --commit "$commit" --tree "$tree" "${tag_args[@]}" --iid "$iid" \
    --build-script-sha256 "$script_sha" "${base_args[@]}" \
    --build-arg "SOURCE_COMMIT=$commit" --wheel "$kernel_wheel"
