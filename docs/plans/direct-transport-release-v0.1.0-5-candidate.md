# Source inputs for direct-transport-v0.1.0-5

This records the proposed sidecar inputs for Avibe 3.2.14. It does not select a
release commit, qualify binaries, create a tag or change the packaged pin.

## Source snapshot

| Input | Value |
| --- | --- |
| Previous pin | `direct-transport-v0.1.0-4` at `9d382198906d3e7ae92d02453efbdc5e0db33fea` (#4111) |
| Master snapshot used for comparison | `2158e98d29f053b751eed953cfe8786e60f49f77` |
| `direct-transport/` Git tree | `9935f3361f32b389cb32cb1cd830693d6b7b461d` |
| `direct-transport/Cargo.lock` SHA-256 | `2f5d62083f076972e1123ccd78e0d5b252dbab4eeaae592edc961cfe7800ebd0` |
| Crate and toolchain | `avibe-direct-transport` 0.1.0, distribution revision 5, Rust 1.91.0 |
| Transport | Stock iroh 1.4.1 (`tls-ring`, no default features), noq 1.4.0 |

Three commits changed `direct-transport/` since the previous release:

- #4319 (`fa5f593db4`) adds a test that a restart replaces the endpoint key.
  The daily restart policy is in the instance, not the sidecar.
- #5265 (`4abd44bf60`) updates the shipped `serde_json` dependency from
  1.0.154 to 1.0.157.
- #5457 (`adbc4b1e26`) is the only production Rust source change. A selected
  public IPv4 or global unicast IPv6 peer sharing an eligible active interface's
  prefix now reports `local` (minimum prefix lengths /16 and /48 respectively).
  This changes [path reporting](../../direct-transport/path-report.md), not
  dialing or admission. The sidecar and interop fixture now name the `netdev`
  versions already in the graph: 0.46.3 on Unix and 0.45.1 on Windows.

## Checks before promotion

Select the exact master tip **after** this record lands. Compare the tree and
lock above and review changes since the snapshot outside the crate, including
`.gitattributes`, the producer and publisher workflows, the shared Apple pins,
scanner and license policy, and the notice and release verification scripts.
Stop for review if the inputs differ. A matching crate tree alone does not
qualify artifacts from another commit.

Require the [full master backstop and trusted iOS RC proof](../release.md#select-the-release-commit)
for that source. Use two independent `direct-transport.yml` runs at the same
commit to compare binaries for macOS arm64/x64, Linux musl arm64/x64 and
Windows x64. Investigate any binary mismatch before proceeding. Archives embed
run identity and build timing; compare archive bytes against the **selected**
complete five-platform run and attempt, never across different builds.

Follow the [publication contract](direct-transport-publication.md). Both
`direct-transport-release.yml` dispatches must use the selected source as the
master workflow revision. If master advances before either dispatch, stop and
qualify the new source. The read-only preparation generates the measured
`direct-transport-release.json`; this document is not a substitute. Publication
requires separate approval of the exact source, tag, run and attempt. Only after
public readback of all eleven assets may a separate pin PR use the published
manifest proposal.
