# s2n with a private AWS-LC FIPS module

The Linux package `s2n/1.7.13@milvus/fips` exports `AWS::s2n` and
`s2n::s2n`. It keeps the same SONAME as the ordinary package. Only
`libs2n.so.1` contains the private crypto implementation. Consumers
can still use OpenSSL 3 for other dependencies.

## Default build

```sh
conan install --requires=s2n/1.7.13@milvus/fips --build=missing
```

This builds s2n-tls 1.7.13 with `S2N_INTERN_LIBCRYPTO=ON`, shared s2n
and tests disabled so the upstream build links the original static
AWS-LC archive with its symbols hidden. The source ZIP, checksum and
build settings for AWS-LC FIPS 4.0.0 follow
[CMVP #5596, Security Policy section 11.1](https://csrc.nist.gov/CSRC/media/projects/cryptographic-module-validation-program/documents/security-policies/140sp5596.pdf#page=85).
The build needs a native Linux x86-64 or arm64 toolchain, CMake, Go,
Perl, unzip and binutils.

## Use a prebuilt s2n installation

```sh
conan install --requires=s2n/1.7.13@milvus/fips --build=missing \
  -c:h user.s2n:prebuilt=/opt/s2n-fips
```

Supply a trusted, ABI-compatible installation with `include/s2n.h`,
`include/s2n/unstable/cleanup.h` and the other matching s2n headers.
The recipe accepts `libs2n.so.1` or `libs2n.so` under `lib/` or `lib64/`.
The library must have SONAME `libs2n.so.1` and embed AWS-LC FIPS privately.
The build host compiles and runs a small client check against the staged
library. This path skips both upstream downloads and library builds.
A missing or invalid installation fails the build. Changing the library
or headers changes the package ID. The package contains copies of these
files, so keep it in your own cache and observe redistribution requirements.

Check the module provenance, operating environment and negotiated TLS
policy for each deployment. The s2n FIPS mode check alone cannot establish
these. OpenSSL's EMS setting does not apply to s2n TLS 1.2 handshakes.

## Verify before publishing

```sh
./scripts/build-and-push.sh s2n 1.7.13 --conanfile fips/conanfile.py \
  --user-channel milvus/fips --repository testing --no-upload
```

The `variants.fips` entry in `recipes/s2n/config.yml` selects this recipe
for PR verification and publishing. Ordinary s2n releases continue to
use `all/conanfile.py`.
