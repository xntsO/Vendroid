# Release notes

The stable tag workflow uses the matching version file, such as [0.3.0.md](0.3.0.md), as the body of the draft GitHub release. For a numbered beta, copy the matching notes, such as [0.3.0-beta.1.md](0.3.0-beta.1.md), into the GitHub prerelease by hand. Check the testing claims against the [release evidence](../release-evidence/0.3.0.md) before publication.

## Outline

1. A heading with the version.
2. What changed, for the people who use the app.
3. What to be careful about, such as erasing the drive.
4. What was and was not tested.
5. The third-party source section below.

## Third-party source section

Every release that carries an APK must include this section, stable or beta. Copy it and keep the version, tag, and commit equal to [`third_party/ventoy/source-lock.json`](../../third_party/ventoy/source-lock.json). For the checked-in app version, CI checks the stable notes and the highest numbered beta notes when those files exist. Keep earlier releases' source references with their original builds.

```markdown
## Third-party source

This release bundles the unmodified boot files of Ventoy 1.1.18, which is GPLv3 software. Their source is tag [`v1.1.18`](https://github.com/ventoy/Ventoy/tree/v1.1.18), commit [`6116894ab8abdf3ef8d43411a6732d34ee19214e`](https://github.com/ventoy/Ventoy/commit/6116894ab8abdf3ef8d43411a6732d34ee19214e), of the Ventoy repository.

The assets below include a copy of that source as `ventoy-1.1.18-source.tar.gz`, Ventoy's license texts as `ventoy-1.1.18-licenses.zip`, and the BusyBox source that Ventoy's binaries come from as `busybox-*.tar.bz2`. `THIRD-PARTY-SOURCES.md` explains each file, and `third-party-sources.sha256` lists their checksums. The same license texts are inside the app.
```

The workflows attach those files. The stable tag workflow adds them to the draft release, and the Google Play workflow adds them to a published prerelease together with the beta APK. Check that they are present before announcing a release. See [licensing](../licensing.md) for what they cover.
