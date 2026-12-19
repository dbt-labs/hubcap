"""Interface for objects useful to processing hub entries"""

from dbt_fusion_package_tools.check_parse_conformance import run_conformance_for_version
from dbt_fusion_package_tools.compatibility import FusionConformanceResult
from hubcap.types import PathLike
from typing import Any, Optional
import hashlib
import json
import logging
import os
import requests
import subprocess

from abc import ABC, abstractmethod
from pathlib import Path

from hubcap import git_helper
from hubcap import helper
from hubcap import package
from hubcap import s3_helper
from hubcap import version
from hubcap.exceptions import PackageError, S3UploadError


class PullRequestStrategy(ABC):
    @abstractmethod
    def pull_request_title(self, org: str, repo: str) -> str:
        pass

    @abstractmethod
    def branch_name(self, org: str, repo: str) -> str:
        pass


class IndividualPullRequests(PullRequestStrategy):
    def pull_request_title(self, org: str, repo: str) -> str:
        return f"hubcap: Bump {org}/{repo}"

    def branch_name(self, org: str, repo: str) -> str:
        return f"bump-{org}-{repo}-{helper.NOW}"


class ConsolididatedPullRequest(PullRequestStrategy):
    def pull_request_title(self, org: str, repo: str) -> str:
        return "hubcap: Bump package versions"

    def branch_name(self, org: str, repo: str) -> str:
        return f"bump-package-versions-{helper.NOW}"


class PackageMaintainer(object):
    def __init__(self, name: str, all_pkgs: object):
        self.name = name
        self.packages = set(all_pkgs)

    def get_name(self):
        return self.name

    def get_packages(self):
        return self.packages

    def __str__(self):
        return f"(maintainer: {self.name}, packages: {self.packages})"

    def __eq__(self, other):
        return (
            self.get_name() == other.get_name()
            and self.get_packages() == self.get_packages()
        )


class UpdateTask(object):
    def __init__(
        self,
        github_username: str,
        github_repo_name: str,
        local_path_to_repo: Path,
        package_name: str,
        existing_tags: list,
        new_tags: list,
        hub_repo: str,
        fusion_binary_path: PathLike,
        s3_config: Optional[dict[str, Any]] = None,
    ):
        self.github_username = github_username
        self.github_repo_name = github_repo_name
        self.hub_version_index_path = self._build_hub_version_index_path(
            local_path_to_repo, hub_repo, github_username, package_name
        )
        self.local_path_to_repo = local_path_to_repo
        self.package_name = package_name
        self.existing_tags = existing_tags
        self.new_tags = new_tags
        self.fusion_binary_path = fusion_binary_path
        self.s3_config = s3_config or {}

    @staticmethod
    def _build_hub_version_index_path(
        local_path_to_repo: Path,
        hub_repo: str,
        github_username: str,
        package_name: str,
    ) -> Path:
        """Locate a package's versions dir, refusing to leave its namespace

        package_name is read from the package's own dbt_project.yml, so it is
        publisher-controlled input to a path join. pathlib keeps ".." literal
        and lets an absolute segment discard everything joined before it, so
        an unchecked name here would write records into another maintainer's
        directory.
        """
        package.validate_hub_path_segment(github_username, "github_username")
        package.validate_hub_path_segment(package_name, "package name")

        namespace_path = (
            Path(os.path.dirname(local_path_to_repo))
            / hub_repo
            / "data"
            / "packages"
            / github_username
        )
        version_index_path = namespace_path / package_name / "versions"

        # the segment checks above already make this unreachable; it is the
        # layer that still has to hold if either is ever loosened
        resolved = version_index_path.resolve()
        namespace_root = namespace_path.resolve()
        if not resolved.is_relative_to(namespace_root) or resolved.relative_to(
            namespace_root
        ).parts != (package_name, "versions"):
            raise PackageError(
                f"refusing to write records for {github_username}/{package_name} "
                f"outside {namespace_root}: resolved to {resolved}"
            )

        return version_index_path

    def run_parse_conformance(
        self, version_tag: str, fusion_binary=None
    ) -> Optional[FusionConformanceResult]:
        try:
            result: Optional[FusionConformanceResult] = run_conformance_for_version(
                self.local_path_to_repo,
                self.package_name,
                version_tag,
                self.package_name,
                fusion_binary=fusion_binary,
            )
            return result
        except Exception as e:
            logging.warning(
                f"parse conformance failed for {self.package_name} {version_tag}: {e}"
            )
            return

    def run(
        self, main_dir: PathLike, pr_strategy: PullRequestStrategy
    ) -> tuple[str, str, str]:
        os.chdir(main_dir)
        # Ensure versions directory for a hub package entry
        Path.mkdir(self.hub_version_index_path, parents=True, exist_ok=True)

        branch_name: str = self.cut_version_branch(pr_strategy)

        # create an updated version of the repo's index.json
        index_filepath: Path = (
            Path(os.path.dirname(self.hub_version_index_path)) / "index.json"
        )
        new_index_entry = self.make_index(
            self.github_username,
            self.github_repo_name,
            self.package_name,
            self.fetch_index_file_contents(index_filepath),
            set(self.new_tags) | set(self.existing_tags),
        )
        with open(index_filepath, "w") as f:
            logging.info(f"writing index.json to {index_filepath}")
            f.write(str(json.dumps(new_index_entry, indent=4)))

        # create a version spec for each tag
        for tag in self.new_tags:
            # go to repo dir to checkout tag and tag-commit specific package list
            os.chdir(self.local_path_to_repo)
            git_helper.run_cmd(f"git checkout --force tags/{tag}")
            packages = package.parse_pkgs(Path(os.getcwd()))
            require_dbt_version = package.parse_require_dbt_version(Path(os.getcwd()))
            package.validate_require_dbt_version(require_dbt_version)
            conformance_result: Optional[
                FusionConformanceResult
            ] = self.run_parse_conformance(str(tag), self.fusion_binary_path)

            # return to hub and build spec
            os.chdir(main_dir)
            package_spec = self.make_spec(
                self.github_username,
                self.github_repo_name,
                self.package_name,
                packages,
                require_dbt_version,
                str(tag),
                conformance_result,
            )

            version_path: Path = self.hub_version_index_path / Path(f"{tag}.json")
            with open(version_path, "w") as f:
                logging.info(f"writing spec to {version_path}")
                f.write(str(json.dumps(package_spec, indent=4)))

            msg: str = f"hubcap: Adding tag {tag} for {self.github_username}/{self.github_repo_name}"
            logging.info(msg)
            git_helper.run_cmd("git add -A")
            subprocess.run(args=["git", "commit", "-am", f"{msg}"], capture_output=True)

        # if succesful return branchname
        return branch_name, self.github_username, self.github_repo_name

    def cut_version_branch(self, pr_strategy: PullRequestStrategy) -> str:
        """designed to be run in a hub repo which is sibling to package code repos"""
        branch_name: str = pr_strategy.branch_name(
            self.github_username, self.github_repo_name
        )
        helper.logging.info(f"checking out branch {branch_name} in the hub repo")

        completed_subprocess: subprocess.CompletedProcess[bytes] = subprocess.run(
            ["git", "checkout", "-q", "-b", branch_name]
        )
        if completed_subprocess.returncode == 128:
            git_helper.run_cmd(f"git checkout -q {branch_name}")

        return branch_name

    def make_index(
        self,
        org_name: str,
        repo: str,
        package_name: str,
        existing: Optional[dict[str, Any]],
        tags,
    ) -> dict[str, Any]:
        description: str = "dbt models for {}".format(repo)
        assets: dict[str, str] = {"logo": "logos/placeholder.svg"}

        if isinstance(existing, dict):
            description = existing.get("description", description)
            assets = existing.get("assets", assets)

        # attempt to grab the latest final version of a project if one exists
        # (and the latest prerelease otherwise)
        latest_version: str = version.latest_version(tags)

        return {
            "name": package_name,
            "namespace": org_name,
            "description": description,
            "latest": latest_version.replace("=", ""),  # LOL
            "assets": assets,
        }

    def fetch_index_file_contents(self, filepath: Path) -> Optional[dict[str, Any]]:
        if os.path.exists(filepath):
            with open(filepath, "rb") as stream:
                existing_index_file_contents: str = (
                    stream.read().decode("utf-8").strip()
                )
                try:
                    existing_index_file_json: Any = json.loads(
                        existing_index_file_contents
                    )
                    if isinstance(existing_index_file_json, dict):
                        return {
                            str(key): value
                            for key, value in existing_index_file_json.items()
                        }
                    else:
                        logging.error(
                            f"JSON in index file at {filepath} is typed as {type(existing_index_file_json)} instead of dict"
                        )
                except json.JSONDecodeError:
                    logging.error(
                        f"Could not decode malformed JSON in index file at {filepath}"
                    )
                except Exception as e:
                    logging.error(
                        f"Exception occurred while decoding index file at {filepath}: {str(e)}"
                    )
        return

    def download(self, url):
        """Get some content to create a sha (very surely) unique to that package version"""
        response = requests.get(url)
        response.raise_for_status()

        file_buf = b""
        for block in response.iter_content(1024 * 64):
            file_buf += block

        return file_buf

    def fetch_tarball(self, url) -> tuple[bytes, str]:
        """Download once so the hub mirror can reuse the contents"""
        logging.info(f"    downloading: {url}")
        contents = self.download(url)
        hasher = hashlib.sha1()
        hasher.update(contents)
        digest = hasher.hexdigest()
        logging.info(f"      SHA1: {digest}")
        return contents, digest

    def upload_hub_tarball(
        self, contents: bytes, org: str, repo: str, version: str
    ) -> Optional[str]:
        """Returns the public hub URL, or None if unconfigured/failed (never blocks the release)"""
        if not self.s3_config:
            logging.info("    no s3 config; skipping hub tarball upload")
            return None

        try:
            return s3_helper.upload_package_tarball(
                contents, org, repo, version, self.s3_config
            )
        except S3UploadError as e:
            logging.warning(
                f"hub tarball upload failed for {org}/{repo} {version}: {e}"
            )
            return None

    def make_spec(
        self,
        org: str,
        repo: str,
        package_name: str,
        packages: list[dict[str, Any]],
        require_dbt_version: list[str],
        version: str,
        conformance_output: Optional[FusionConformanceResult] = None,
    ):
        """The hub needs these specs for packages to be discoverable by deps and on the web"""
        tarball_url = "https://codeload.github.com/{}/{}/tar.gz/{}".format(
            org, repo, version
        )
        tarball_contents, sha1 = self.fetch_tarball(tarball_url)

        downloads: dict[str, Any] = {
            "tarball": tarball_url,
            "format": "tgz",
            "sha1": sha1,
        }

        # mirror the release on the hub so deps need not reach github directly
        hub_url = self.upload_hub_tarball(tarball_contents, org, repo, version)
        if hub_url:
            # the mirror is the same bytes, so it shares the source tarball's sha1
            downloads["hub"] = {"tarball": hub_url, "format": "tgz", "sha1": sha1}

        # note: some packages do not have a packages.yml
        spec = {
            "id": "{}/{}/{}".format(org, package_name, version),
            "name": package_name,
            "version": version,
            "published_at": "1970-01-01T00:00:00.000000+00:00",
            "packages": packages,
            "require_dbt_version": require_dbt_version,
            "works_with": [],
            "_source": {
                "type": "github",
                "url": "https://github.com/{}/{}/tree/{}/".format(org, repo, version),
                "readme": "https://raw.githubusercontent.com/{}/{}/{}/README.md".format(
                    org, repo, version
                ),
            },
            "downloads": downloads,
        }
        if conformance_output is not None:
            spec["fusion_compatibility"] = conformance_output.to_dict()
            spec["fusion_compatibility"]["fusion_compatible_download"] = {}
        else:
            spec["fusion_compatibility"] = {}
        return spec
