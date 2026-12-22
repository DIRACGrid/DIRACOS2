#!/usr/bin/env python
import argparse
import difflib
from pathlib import Path
from io import BytesIO
import logging
import re
import subprocess
import tempfile
import zipfile

from packaging.version import Version, InvalidVersion
import requests
from uritemplate import expand as uri_expand

END_HEADER_MAGIC = b"@@END_HEADER@@"
PLATFORM_MAPPING = {
    "linux-64": "Linux-x86_64",
    "linux-aarch64": "Linux-aarch64",
    "osx-64": "Darwin-x86_64",
    "osx-arm64": "Darwin-arm64",
}
logging.basicConfig(level=logging.INFO)


def main(
    run_id=None,
    artifacts_dir=None,
    requested_version=None,
    workflow_fn="build-and-test.yml",
    release_notes_fn=None,
    dry_run=True,
):
    """Make a new release of DIRACOS2 based on a GitHub Actions CI run

    Releases are made by:

    1. Download the artifact from a GitHub Actions CI run
    2. Editing it in place to change the version number
    3. Creating a draft release in GitHub
    4. Uploading release artifacts to the draft

    The script stops there. A release manager then publishes the draft on GitHub, which
    creates the tag: the workflow token is not allowed to create tags.

    Authentication is performed using the GitHub API token which is automatically made available
    to all GitHub Actions jobs.

    :param str run_id: The GitHub Actions run ID or, if missing, defaults to the most recent
    :param str artifacts_dir: Directory containing artefacts
    :param str requested_version: A version to embed in the DIRACOS2 installer, overriding
        the pre-existing value from when it was built. Defaults to the version after the
        latest published release.
    :param str workflow_fn: The name of the GitHub Actions workflow configuration file
    :param str release_notes_fn: Path to a file containing release notes
    """
    if run_id is None and not artifacts_dir:
        # Find the run pipeline for the main branch
        r = requests.get(
            f"{api_root}/actions/workflows/{workflow_fn}/runs",
            params={"branch": "main"},
            headers=headers,
        )
        r.raise_for_status()
        # The branch filter also matches pull requests from a "main" branch in a fork
        runs = [
            run
            for run in r.json()["workflow_runs"]
            if (run["head_repository"] or {}).get("id") == run["repository"]["id"]
        ]
        run_id = runs[0]["id"]
        logging.info(f"Run ID was not provided, using: {run_id}")

    this_version = requested_version or get_next_version(get_releases())
    logging.info(f"{'Mock release' if dry_run else 'Releasing'} {this_version}")

    # Download the artifacts
    installers = {}
    for platform in PLATFORM_MAPPING:
        logging.info(f"Getting installer for {platform}")
        if artifacts_dir:
            assert dry_run
            installers[platform] = get_installer_artifacts_local(
                artifacts_dir, platform
            )
        else:
            installers[platform] = get_installer_artifacts(run_id, platform)

        # Patch the installer to be the requested version
        header, installer_data = installers[platform]["installer"].split(
            END_HEADER_MAGIC, 1
        )
        header = header.decode()
        installer_metadata = dict(re.findall(r"# ([A-Z]+): +(.+)", header))
        logging.info(f"Found installer metadata {installer_metadata}")
        # There should be one instance of the version string in the header, one
        # to set $INSTALLER_VER and the rest should be "DIRACOS $VER".
        assert (
            header.count(installer_metadata["VER"])
            == header.count(f"DIRACOS {installer_metadata['VER']}") + 2
        )
        # Update the version in the installer to be the requested one
        header = header.replace(installer_metadata["VER"], this_version)
        installers[platform]["installer"] = (
            header.encode() + END_HEADER_MAGIC + installer_data
        )

    # Load the release notes
    release_notes = make_release_notes(this_version, installers)

    if dry_run:
        print(release_notes)
    else:
        make_draft_release(installers, this_version, release_notes)


def get_artifacts_zip(artifacts, artifact_name):
    """Download an artifact from a GitHub actions CI run

    :param dict artifacts: Mapping of artifacts names to data from
        https://developer.github.com/v3/actions/artifacts/#list-workflow-run-artifacts
    :param str artifact_name: The key in the dictionary to download
    :returns: An in-memory zipfile.ZipFile object
    """
    r = requests.get(
        artifacts[artifact_name]["archive_download_url"],
        headers={"Authorization": f"token {token}"},
        stream=True,
    )
    r.raise_for_status()
    decoding_classes = {
        "application/zip": zipfile.ZipFile,
        "zip": zipfile.ZipFile,
    }
    return decoding_classes[r.headers["Content-Type"]](BytesIO(r.content))


def get_releases():
    """Get the releases of DIRACOS2, drafts included if the token can see them"""
    r = requests.get(f"{api_root}/releases", params={"per_page": 100}, headers=headers)
    r.raise_for_status()
    return r.json()


def get_next_version(releases):
    """Get the version after the latest published release, e.g. 2.66 after 2.65 or 2.65.1

    :param list releases: The releases, as returned by ``get_releases``
    """
    versions = []
    for release in releases:
        if release["draft"] or release["prerelease"]:
            continue
        try:
            versions.append(Version(release["tag_name"]))
        except InvalidVersion:
            logging.info(f"Skipping invalid tag {release['tag_name']}")
    latest = max(versions).release
    return f"{latest[0]}.{latest[1] + 1}"


def get_installer_artifacts(run_id, platform):
    """Download the artifacts from a GitHub Actions run

    :param int run_id: The GitHub Actions run ID to download artifacts from
    :param str platform: The platform to download the installer for
    :raises RuntimeError: The GitHub Actions run was not successful
    :returns: A dictionary containing:
        * ``commit_hash``: Git revision used for the given Run ID
        * ``environment_yaml``: The `str` corresponding to the ``environment.yaml``
          generated by the DIRACOS2 installer
        * ``installer``: The `bytes` corresponding to the DIRACOS2 installer itself
    """
    result = {}

    r = requests.get(f"{api_root}/actions/runs/{run_id}", headers=headers)
    r.raise_for_status()
    run_info = r.json()
    if run_info["conclusion"] != "success":
        raise RuntimeError(
            f"Run {run_id} has not succeeded, its status is {run_info['conclusion']}"
        )
    result["commit_hash"] = run_info["head_sha"]

    r = requests.get(f"{api_root}/actions/runs/{run_id}/artifacts", headers=headers)
    r.raise_for_status()
    artifacts = {x["name"]: x for x in r.json()["artifacts"]}

    if platform == "linux-64":
        result["environment_yaml"] = (
            get_artifacts_zip(artifacts, f"environment-yaml-{platform}")
            .read("environment.yaml")
            .decode()
        )

    installer_zip = get_artifacts_zip(artifacts, f"installer-{platform}")
    if len(installer_zip.filelist) != 1:
        raise NotImplementedError(installer_zip.filelist)
    installer_info = installer_zip.filelist.pop()
    logging.info(f"Found installer: {installer_info.filename}")
    result["installer"] = installer_zip.read(installer_info)

    return result


def get_installer_artifacts_local(artifacts_dir, platform):
    """Download the artifacts from a GitHub Actions run

    :param str artifacts_dir: Directory containing artefacts
    :param str platform: The platform to download the installer for
    :returns: A dictionary containing:
        * ``environment_yaml``: The `str` corresponding to the ``environment.yaml``
          generated by the DIRACOS2 installer
        * ``installer``: The `bytes` corresponding to the DIRACOS2 installer itself
    """
    result = {}
    if platform == "linux-64":
        result["environment_yaml"] = (
            Path(artifacts_dir) / f"environment-yaml-{platform}" / "environment.yaml"
        ).read_text()
    result["installer"] = next(
        (Path(artifacts_dir) / f"installer-{platform}").glob(f"DIRACOS*.sh")
    ).read_bytes()
    return result


def changes_since_last_version(version, environment_yaml, platform):
    """Generate diffs of the packages installed since the previous version

    :param str version: The version of the new release
    :param str environment_yaml: The `str` corresponding to the ``environment.yaml``
        generated by the DIRACOS2 installer
    :param str platform: The platform to compare against
    :returns: A tuple of the:
        * The version number of the previous release
        * A diff of changes to the environment.yaml specification with build strings ignored
        * A diff of changes to the environment.yaml specification
    """
    alt_platform = PLATFORM_MAPPING[platform]

    # Find the previous release
    releases = {}
    for release in get_releases():
        if release["draft"]:
            continue
        for asset in release["assets"]:
            # TODO: This first entry should be removed
            if asset["name"] in [
                "DIRACOS-environment.yaml",
                f"DIRACOS-{alt_platform}-environment.yaml",
            ]:
                break
        else:
            raise NotImplementedError(
                f"Failed to find DIRACOS-environment.yaml for {release['tag_name']}"
            )
        try:
            tag_version = Version(release["tag_name"])
        except InvalidVersion:
            logging.info(f"Skipping invalid tag {release['tag_name']}")
        else:
            releases[tag_version] = asset["browser_download_url"]
    version = Version(version)
    sorted_releases = sorted(list(releases) + [version])
    previous_version = sorted_releases[sorted_releases.index(version) - 1]

    # Download the previous release's environment.yaml
    previous_yaml_url = releases[previous_version]
    r = requests.get(previous_yaml_url)
    r.raise_for_status()
    previous_environment_yaml = r.text

    # Generate the full diff
    diff_full = "\n".join(
        difflib.unified_diff(
            previous_environment_yaml.split("\n"),
            environment_yaml.split("\n"),
            n=0,
            lineterm="",
        )
    )

    # Generate the diff ignoring build numbers
    pattern = re.compile(r"(^\s+\- [^=]+=[^=]+)=[^=]+$", re.MULTILINE)
    previous_environment_yaml = pattern.sub(r"\1", previous_environment_yaml)
    environment_yaml = pattern.sub(r"\1", environment_yaml)
    diff_without_builds = "\n".join(
        difflib.unified_diff(
            previous_environment_yaml.split("\n"),
            environment_yaml.split("\n"),
            n=0,
            lineterm="",
        )
    )

    return str(previous_version), diff_without_builds, diff_full


def make_release_notes(version, installers):
    """Generate release notes

    :param str version: The version of the new release
    :param bytes installers: The result of ``get_installer_artifacts``
    """
    r = requests.get(
        "https://raw.githubusercontent.com/DIRACGrid/DIRAC/integration/"
        "docs/diracdoctools/scripts/dirac-docs-get-release-notes.py"
    )
    r.raise_for_status()
    with tempfile.NamedTemporaryFile(delete=False, mode="wt") as tmp:
        tmp.write(r.text)

    release_notes = subprocess.check_output(
        [
            "python",
            tmp.name,
            "--sinceLatestTag",
            "-r=DIRACGrid/DIRACOS2",
            "--branches=main",
            f"--token={token}",
        ],
        text=True,
    )
    release_notes = "\n".join(release_notes.split("\n")[2:]).strip()

    previous_version, diff_without_builds, diff_full = changes_since_last_version(
        version, installers["linux-64"]["environment_yaml"], "linux-64"
    )
    return "\n".join(
        [
            "## Release notes",
            "",
            release_notes,
            "",
            "## Package list",
            "",
            "<details>",
            "  <summary>Click to expand!</summary>",
            "",
            "```yaml",
            installers["linux-64"]["environment_yaml"],
            "```",
            "</details>",
            "",
            f"## Changes with respect to {previous_version} ignoring build strings",
            "",
            "<details>",
            "  <summary>Click to expand!</summary>",
            "",
            "```diff",
            diff_without_builds,
            "```",
            "</details>",
            "",
            f"## Full changes with respect to {previous_version}",
            "",
            "<details>",
            "  <summary>Click to expand!</summary>",
            "",
            "```diff",
            diff_full,
            "```",
            "</details>",
        ]
    )


def make_draft_release(installers, version, release_notes):
    """Create a draft GitHub release using the given data

    The release stays a draft, so the "latest" release never corresponds to one without
    artifacts uploaded. A release manager publishes it.

    :param bytes installers: The result of ``get_installer_artifacts``
    :param str version: The version of the new release
    :param str release_notes: Release notes to include in the release description
    """
    if any(release["tag_name"] == version for release in get_releases()):
        raise RuntimeError(
            f"A release or a draft already exists for {version}: delete the draft or "
            "choose another version"
        )

    # Create a draft release
    r = requests.post(
        f"{api_root}/releases",
        json={
            "name": f"DIRACOS {version}",
            "tag_name": version,
            "target_commitish": installers["linux-64"]["commit_hash"],
            "body": release_notes,
            "draft": True,
            "prerelease": Version(version).is_prerelease,
        },
        headers=headers,
    )
    if r.status_code in (403, 404):
        # The workflow token cannot target a commit whose workflow files differ from main
        raise RuntimeError(
            f"GitHub refused to create the draft ({r.status_code}: {r.text}). If the "
            "workflow files changed on main since this build, use a newer build of main"
        )
    r.raise_for_status()
    release_data = r.json()
    logging.info(f"Created draft release at: {release_data['html_url']}")

    for platform, installer in installers.items():
        alt_platform = PLATFORM_MAPPING[platform]

        # Upload the installer
        r = requests.post(
            uri_expand(
                release_data["upload_url"],
                name=f"DIRACOS-{version}-{alt_platform}.sh",
            ),
            data=installer["installer"],
            headers={**headers, "Content-Type": "application/x-sh"},
        )
        r.raise_for_status()

        # Upload the installer again with a stable filename
        r = requests.post(
            uri_expand(
                release_data["upload_url"],
                name=f"DIRACOS-{alt_platform}.sh",
            ),
            data=installer["installer"],
            headers={**headers, "Content-Type": "application/x-sh"},
        )
        r.raise_for_status()

        if platform != "linux-64":
            logging.warning(
                "Skipping upload of environment.yaml, "
                "currently only supported for linux-64"
            )
            continue

        # Upload the environment.yaml
        r = requests.post(
            uri_expand(
                release_data["upload_url"],
                name=f"DIRACOS-{version}-{alt_platform}-environment.yaml",
            ),
            data=installer["environment_yaml"],
            headers={**headers, "Content-Type": "application/x-yaml"},
        )
        r.raise_for_status()

        # Upload the environment.yaml with a stable filename
        r = requests.post(
            uri_expand(
                release_data["upload_url"],
                name=f"DIRACOS-{alt_platform}-environment.yaml",
            ),
            data=installer["environment_yaml"],
            headers={**headers, "Content-Type": "application/x-yaml"},
        )
        r.raise_for_status()

    logging.info(f"Review and publish the draft: {release_data['html_url']}")


# Crude unit tests for get_next_version
def _release(tag, draft=False, prerelease=False):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease}


assert get_next_version([_release("2.9"), _release("2.65")]) == "2.66"
assert get_next_version([_release("2.65"), _release("2.65.1")]) == "2.66"
assert get_next_version([_release("2.65"), _release("2.66", draft=True)]) == "2.66"
assert (
    get_next_version([_release("2.65"), _release("2.66a1", prerelease=True)]) == "2.66"
)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--token", required=True)
    parser.add_argument("--owner", default="DIRACGrid")
    parser.add_argument("--repo", default="DIRACOS2")

    parser.add_argument("--run-id")
    parser.add_argument("--version")
    parser.add_argument("--artifacts-dir")
    parser.add_argument("--make-release", action="store_true")
    args = parser.parse_args()

    token = args.token
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"token {token}",
    }
    api_root = f"https://api.github.com/repos/{args.owner}/{args.repo}"

    if args.version and args.version.startswith("v"):
        raise ValueError('For consistency versions must not start with "v"')

    main(
        run_id=int(args.run_id) if args.run_id else None,
        artifacts_dir=args.artifacts_dir,
        requested_version=str(Version(args.version)) if args.version else None,
        dry_run=not args.make_release,
    )
