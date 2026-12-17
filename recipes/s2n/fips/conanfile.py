import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from conan import ConanFile
from conan.errors import ConanInvalidConfiguration
from conan.tools.build import build_jobs, cross_building
from conan.tools.cmake import CMake, CMakeToolchain, cmake_layout
from conan.tools.files import copy, download, get, rmdir

required_conan_version = ">=2.25.1"


class FipsS2n(ConanFile):
    """Keep AWS-LC private to the shared s2n library used by AWS CRT."""

    name = "s2n"
    homepage = "https://github.com/aws/s2n-tls"
    license = "Apache-2.0"
    package_type = "library"
    settings = "os", "arch", "compiler", "build_type"
    exports_sources = "test_package/test_package.c"
    options = {"shared": [True]}
    default_options = {"shared": True}

    def layout(self):
        cmake_layout(self)

    def validate(self):
        if (
            self.settings.os != "Linux"
            or self.settings.arch not in ("x86_64", "armv8")
            or cross_building(self)
        ):
            raise ConanInvalidConfiguration("AWS-LC FIPS requires a native Linux x86-64 or arm64 build")

    def _prebuilt_files(self):
        prefix = self.conf.get("user.s2n:prebuilt")
        if prefix is None:
            return {}
        root = Path(prefix)
        if not root.is_absolute():
            raise ConanInvalidConfiguration("user.s2n:prebuilt must be an absolute s2n installation prefix")
        # Keep links relative inside the package and copy bytes from the supplied files.
        library = next(
            (
                root / lib / name
                for lib in ("lib", "lib64")
                for name in ("libs2n.so.1", "libs2n.so")
                if (root / lib / name).is_file()
            ),
            None,
        )
        headers = root / "include"
        if (
            not library
            or not (headers / "s2n.h").is_file()
            or not (headers / "s2n/unstable/cleanup.h").is_file()
        ):
            raise ConanInvalidConfiguration(f"Missing libs2n.so or s2n development headers in {root}")
        files = {"lib/libs2n.so.1.0.0": library, "include/s2n.h": headers / "s2n.h"}
        for header in sorted((headers / "s2n").rglob("*.h")):
            files[str(header.relative_to(root))] = header
        return files

    def package_id(self):
        # Replacing the library or headers in-place must invalidate the package.
        files = self._prebuilt_files()
        if files:
            digest = hashlib.sha256()
            for name, path in files.items():
                digest.update(name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
            self.info.conf.define("user.s2n:prebuilt", digest.hexdigest())

    def generate(self):
        if self.conf.get("user.s2n:prebuilt") is not None:
            return
        tc = CMakeToolchain(self)
        tc.variables["BUILD_TESTING"] = False
        tc.variables["S2N_INTERN_LIBCRYPTO"] = True
        tc.variables["S2N_ENFORCE_PROPER_LIBCRYPTO_FEATURE_PROBE"] = True
        tc.variables["UNSAFE_TREAT_WARNINGS_AS_ERRORS"] = False
        tc.variables["CMAKE_TRY_COMPILE_CONFIGURATION"] = str(self.settings.build_type)
        tc.generate()

    def _build_aws_lc(self):
        module = self.conan_data["aws_lc"][str(self.version)]
        # Security Policy section 11.1 specifies a ZIP with executable scripts.
        download(self, module["url"], filename="aws-lc.zip", sha256=module["sha256"])
        self.run("unzip -q aws-lc.zip")
        (source,) = Path(self.build_folder).glob("aws-lc-*/CMakeLists.txt")
        build = Path(self.build_folder) / "module-build"
        prefix = Path(self.build_folder) / "module-install"
        env = os.environ.copy()
        for flag in ("CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS"):
            env.pop(flag, None)

        def run_cmake(*args):
            # build-and-push captures stdout as the Conan dependency graph.
            subprocess.run(["cmake", *args], env=env, stdout=sys.stderr, check=True)

        run_cmake("-S", source.parent, "-B", build, "-DFIPS=1", "-DCMAKE_BUILD_TYPE=RelWithDebInfo")
        run_cmake("--build", build, "--parallel", str(build_jobs(self)))
        bssl = build / "tool" / "bssl"
        for command, expected in (("isfips", "1"), ("version", module["version"])):
            if subprocess.check_output([bssl, command], text=True).strip() != expected:
                raise ConanInvalidConfiguration(f"Unexpected AWS-LC FIPS {command}")
        run_cmake("--install", build, "--prefix", prefix)
        (crypto_config,) = prefix.glob("lib*/crypto/cmake/crypto-config.cmake")
        return crypto_config.parent

    def build(self):
        # source() is shared across package IDs. Fetch only in the source-build
        # branch so using a prebuilt prefix never downloads either project.
        if self.conf.get("user.s2n:prebuilt") is not None:
            return
        get(self, **self.conan_data["sources"][str(self.version)], destination="s2n-src", strip_root=True)
        crypto = self._build_aws_lc()
        cmake = CMake(self)
        cmake.configure(
            build_script_folder=os.path.join(self.build_folder, "s2n-src"),
            variables={"crypto_DIR": str(crypto), "CMAKE_FIND_PACKAGE_PREFER_CONFIG": True},
        )
        cmake.build()

    def package(self):
        dest = Path(self.package_folder)
        files = self._prebuilt_files()
        if files:
            for name, path in files.items():
                target = dest / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
            (dest / "lib/libs2n.so.1").symlink_to("libs2n.so.1.0.0")
            (dest / "lib/libs2n.so").symlink_to("libs2n.so.1")
        else:
            CMake(self).install()
            rmdir(self, str(dest / "lib/s2n"))
            for project, pattern in (("aws-lc", "aws-lc-*/LICENSE"), ("s2n", "s2n-src/LICENSE")):
                (license_file,) = Path(self.build_folder).glob(pattern)
                copy(self, "LICENSE", src=str(license_file.parent), dst=str(dest / "licenses" / project))

        library = dest / "lib/libs2n.so.1"
        if b"AWS-LC FIPS " not in library.read_bytes():
            raise ConanInvalidConfiguration("Expected s2n built with AWS-LC FIPS")
        dynamic = subprocess.check_output(["readelf", "-d", library], text=True)
        if not re.search(r"\(SONAME\).*\[libs2n\.so\.1\]", dynamic) or re.search(
            r"\blib(crypto|ssl)\.so", dynamic
        ):
            raise ConanInvalidConfiguration("Expected libs2n.so.1 with a private AWS-LC FIPS module")
        symbols = subprocess.check_output(["nm", "-D", "--defined-only", library], text=True)
        if re.search(r"\b(awslc_|EVP_|OPENSSL_|CRYPTO_|FIPS_mode)", symbols):
            raise ConanInvalidConfiguration("libs2n must not export libcrypto symbols")
        if files:
            # A consumer's 'conan install --build=missing' skips test_package.
            # Exercise the supplied library before caching it under the FIPS channel.
            probe = Path(self.build_folder) / "check-s2n"
            source = Path(self.source_folder) / "test_package/test_package.c"
            subprocess.run(
                ["cc", "-I", dest / "include", source, library, "-o", probe], check=True, stdout=sys.stderr
            )
            subprocess.run(
                [probe],
                env={**os.environ, "LD_LIBRARY_PATH": str(dest / "lib")},
                check=True,
                stdout=sys.stderr,
            )

    def package_info(self):
        self.cpp_info.set_property("cmake_target_name", "AWS::s2n")
        self.cpp_info.set_property("cmake_target_aliases", ["s2n::s2n"])
        self.cpp_info.libs = ["s2n"]
        self.cpp_info.system_libs = ["m", "pthread"]
