# Tailscale ARM Binaries (Not Bundled)

Place the official static Linux ARM (`arm`) binaries `tailscale` and `tailscaled` here before copying `tailscale-kit/` to your Kindle Scribe.

1. Download the static ARM tarball (`tailscale_<version>_arm.tgz`) from [pkgs.tailscale.com/stable](https://pkgs.tailscale.com/stable/).
2. Verify the `.sha256` checksum against the official release.
3. Extract `tailscale` and `tailscaled` into this directory (`tailscale-kit/bin/`).

The kit scripts in `tailscale-kit/scripts/` were tested against the version recorded in `tailscale-kit/VERSION.txt`.
