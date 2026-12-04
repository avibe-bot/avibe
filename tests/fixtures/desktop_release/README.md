# Desktop release fixtures

The version-named directories contain published release sidecars. Tests replace
only the large installers with small local files and update their checksum rows;
these tests establish metadata compatibility, not installer authenticity.

`historical-c1d-sources.json` is the independent, repository-owned source manifest
read with `git show <commit>:desktop/cua-driver/sources.json` on December 4, 2026.
It is not reconstructed from those release sidecars. All four independently
resolved local release tags contain the same manifest:

| Tag | Exact tag commit |
| --- | --- |
| `v3.2.7` | `af7d0fb9ceebf7c961bdd21afa36e2bf6898f84b` |
| `v3.2.8` | `643075b3fa441939e4aa476e53cff747703e22a3` |
| `gh-v3.2.10rc1` | `56e006ebd89c50d55ce5bbbbd57e8568ce3b98e4` |
| `gh-v3.2.11rc7` | `c9bc6cdb239cc749e1056611124225b243289bbf` |

Original LF file SHA-256:
`4fd3e168b0ffd7f633f8847feb1d57bb1f6ea7f0c6f129e6d9875407d9a442a3`.
The hermetic historical-verifier tests substitute only Git's reads using these
independent bindings and manifest bytes. Production selection, parsing and
complete provenance comparison still run unchanged.

The additional RC7 Windows SOURCE fixture is the exact published
`Avibe_3.2.11-rc.7_x86_64-pc-windows-msvc.SOURCE.json` from
`avibe-bot/avibe` release `gh-v3.2.11rc7`, GitHub asset `828347274`.
Downloaded bytes (including CRLF) match GitHub's independently reported SHA-256
`937891bd64be1fa1e5bef5b5af3b378c8ddb4bb7ea38e9855bbf1db7aa52cb94`.
It exercises source schema5 and the complete inner-signed Windows patch chain,
which the earlier schema4 Windows records do not bind. Its trusted manifest
was independently read from the RC7 Git commit above and matches the same
`historical-c1d-sources.json` digest. No installer or signing code is executed.
Tests pair this real SOURCE record with test-owned installer/Runtime metadata
and explicitly declared signature layers; that proves metadata-consumer
compatibility, not the authenticity of those stand-ins.
