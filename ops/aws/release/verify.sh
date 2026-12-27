#!/usr/bin/env bash
set -euo pipefail
commit=${1:?Expected the service commit}
release_sha256=${2:?Expected the release SHA-256}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates libcrypt1 libffi8 libgmp10 libpq5 libreadline8t64 libssl3t64 libyaml-0-2 zlib1g

sha256sum --check --strict release.tar.gz.sha256
printf '%s  release.tar.gz\n' "$release_sha256" | sha256sum --check --strict
test "$(cat COMMIT)" = "$commit"

install_dir=$(mktemp -d)
trap 'rm -rf "$install_dir"' EXIT
tar -xzf release.tar.gz -C "$install_dir"
test "$(cat "$install_dir/COMMIT")" = "$commit"
export PATH="$install_dir/ruby/bin:$PATH"
cd "$install_dir/app"

bundle check
web_entry=$(sed -n 's/^web: //p' Procfile)
read -r -a web_command <<< "$web_entry"
test "${#web_command[@]}" -gt 0
"${web_command[@]}" --version

bundle exec ruby -ropenssl -rpsych -rpg -rnokogiri -rbcrypt -rbootsnap -e 'puts RUBY_DESCRIPTION'
while IFS= read -r -d '' library; do
  dependencies=$(ldd "$library")
  if [[ "$dependencies" == *"not found"* ]]; then
    printf '%s\n%s\n' "$library" "$dependencies" >&2
    exit 1
  fi
done < <(find "$install_dir/ruby" -type f -name '*.so' -print0)
