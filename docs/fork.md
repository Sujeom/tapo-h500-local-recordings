# Fork development

The existing integration domain and entity identifiers are retained. Run only one copy
of `tapo_h500`. Local operation is the default. The optional paired bridge handles
media transfers when explicitly enabled. An unpaired installation can stay on TCP.
The P2P experiment is separate and is excluded from this integration.

## Changes in 0.130.0

- Play indexed recordings on demand and recover missing previews for either lens.
- Generate temporary MP4 exports and clean up expired exports.
- Review storage by camera, including standalone previews and shared folders.
- See the optional bridge status and select it through the hub switch.

## Updates

Use `develop` for integration work and `main` for reviewed releases. Check upstream
changes against the original project before merging. Keep the same domain during
upgrades. A development artifact is a test build, not a HACS release.

After the workflow is on the default branch, GitHub Actions checks PyPI weekly on
Tuesdays at 06:27 UTC. Enable Actions and allow GitHub Actions to create pull
requests in the repository settings. The check runs against develop. It ignores
older, prerelease and withdrawn builds. A new pin runs the test suite and a
separate import check with real PyTapo before a pull request is proposed.
Review compatibility with other integrations sharing the dependency and test
playback and previews on hardware before merging. The bridge has its own pin.

The verify workflow produces a ZIP from tracked integration files and the license.
To release, review the changelog and tests, merge to main and use an annotated
version tag matching the manifest. The release workflow publishes GitHub releases
on version tags. No workflow updates a running Home Assistant installation.
