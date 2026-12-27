#!/usr/bin/env bash
set -euo pipefail

extract_app_archive() {
  local source_dir=$1
  local commit=$2
  local destination=$3
  local tar_args=(-x)
  local git_args=(-c safe.directory="$source_dir" -C "$source_dir")
  if [[ -n "${RELEASE_GIT_DIR:-}" ]]; then
    git_args+=(--git-dir="$RELEASE_GIT_DIR")
  fi

  # Exclude only top-level bin/aws during extraction without requiring it in older commits.
  if tar --version 2>/dev/null | grep -q 'GNU tar'; then
    tar_args+=(--anchored --exclude='bin/aws')
  else
    tar_args+=(--exclude='^bin/aws$')
  fi
  tar_args+=(-C "$destination")

  # Include tracked application files only. These config files take deployment settings from the environment.
  git "${git_args[@]}" archive "$commit" -- \
    .ruby-version Gemfile Gemfile.lock Procfile Rakefile app bin config.ru db public \
    config/application.rb config/boot.rb config/client.yml config/database.yml config/environment.rb \
    config/environments/production.rb config/initializers config/locales config/newrelic.yml \
    config/puma.rb config/routes.rb | tar "${tar_args[@]}"
}

main() {
  local commit=${1:?Expected the service commit}
  local ruby_version=${2:?Expected the pinned Ruby version}
  local bundler_version=${3:?Expected the pinned Bundler version}
  local output=${4:?Expected the release output directory}

  local source_dir=$PWD
  work_dir=$(mktemp -d)
  trap 'rm -rf "${work_dir:-}"' EXIT
  local release="$work_dir/release"
  mkdir -p "$release/app"

  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends \
    ca-certificates curl g++ gcc git libcrypt-dev libffi-dev libgmp-dev libpq-dev libreadline-dev \
    libssl-dev libyaml-dev make zlib1g-dev

  local ruby_series=${ruby_version%.*}
  curl --fail --show-error --silent --location --retry 3 \
    "https://cache.ruby-lang.org/pub/ruby/$ruby_series/ruby-$ruby_version.tar.gz" \
    --output "$work_dir/ruby.tar.gz"
  tar -xzf "$work_dir/ruby.tar.gz" -C "$work_dir"
  (
    cd "$work_dir/ruby-$ruby_version"
    ./configure --prefix="$release/ruby" --enable-load-relative --disable-install-doc
    make -j"$(nproc)"
    make install
  )

  extract_app_archive "$source_dir" "$commit" "$release/app"

  export PATH="$release/ruby/bin:$PATH"
  # Replace the executable from Ruby’s default Bundler with the pinned Bundler wrapper.
  gem install bundler --version "$bundler_version" --no-document --env-shebang --force
  (
    cd "$release/app"
    bundle "_${bundler_version}_" config set --local without "development test"
    BUNDLE_FROZEN=true bundle "_${bundler_version}_" install --jobs "$(nproc)" --retry 3
  )

  # RubyGems writes executables with the build path in the shebang unless configured otherwise.
  local executable
  for executable in "$release"/ruby/bin/*; do
    if grep -Iq "^#!$release/ruby/bin/ruby" "$executable"; then
      sed -i "1s|^#!$release/ruby/bin/ruby|#!/usr/bin/env ruby|" "$executable"
    fi
  done

  printf '%s\n' "$commit" > "$release/COMMIT"
  tar --owner=0 --group=0 --numeric-owner -czf "$output/release.tar.gz" -C "$release" .
  cp "$release/COMMIT" "$output/COMMIT"
  (
    cd "$output"
    sha256sum release.tar.gz > release.tar.gz.sha256
  )
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
