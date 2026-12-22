# Repository signing key

`repo-key.asc` is the public half of the key that signs every package and
the repository database. Only the public key belongs here; never commit the
private signing key.

Fingerprint (verify this exact value before trusting the key):

```
394F 275E 3772 D671 2500  9847 A8CB 77F6 A282 3A5A
```

The same key is published as the `repo-key.asc` release asset for
convenience, but the release is mutable, so it is not the source of truth:
check the downloaded key's fingerprint against the value above (and against
this committed copy) before `pacman-key --lsign-key`. If they differ, do not
install from the repository and treat the release as compromised.

Rotation: publish the new public key here and in the README fingerprint in
the same commit that switches the signing secret, keep the old key listed
until every published package is re-signed, and announce the change in the
commit message. A silent fingerprint change is a red flag, not a rotation.
