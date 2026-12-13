"""stlite app: pick a workflow ref, deploy it, edit its configuration."""

from __future__ import annotations

import json
from functools import partial

import streamlit as st

from snakelit.editor.config import schema_config
from snakelit.types import Ref
from snakelit.version_picker import repository_picker, version_picker
from snakelit.filetypes import suffix
from snakelit.merge import diff_files, render_merge
from snakelit.utils import zip as archive
from catalog_webapp.auth import render_auth
from catalog_webapp.deploy import DeployError, deploy
from catalog_webapp.editor import edit_for, select_schema_edit
from catalog_webapp.file_explorer import FileExplorer
from catalog_webapp.fs import DeploymentFS
from catalog_webapp.github import GitHub, GitHubError
from catalog_webapp.publish import publish_form, repo_name
from catalog_webapp.stlite import flush_spinner

st.set_page_config(page_title="Deploy a Snakemake workflow")


def _bootstrap() -> dict:
    """Read the parameters that index.html mounted from the page URL."""
    try:
        with open("bootstrap.json", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}


def _github_repository(source: str):
    path = source.strip().rstrip("/")
    if path.startswith("https://github.com/"):
        path = path.removeprefix("https://github.com/").removesuffix(".git")
    if path.rsplit("/", 1)[-1] not in (".", ".."):
        return repo_name(path)


bootstrap = _bootstrap()
with st.sidebar:
    gh = GitHub(
        render_auth(
            oauth_origin=bootstrap.get("oauth_origin", ""),
            oauth_component=bootstrap.get("oauth_component", ""),
        )
    )


heading = st.container()
with st.container(horizontal=True):
    choose_another_workflow, deploy_slot = st.columns(
        [3, 1], vertical_alignment="bottom"
    )
    if choose_another_workflow.button(
        "choose another workflow", key="choose-workflow", width="stretch"
    ):
        st.session_state["choosing-workflow"] = not st.session_state.get(
            "choosing-workflow", False
        )
        st.session_state.pop("choosing-version", None)

initial_source = bootstrap.get("repo", "")
initial_repo = _github_repository(initial_source)
repositories: list[str] = st.session_state.setdefault("workflow-repositories", [])
# Streamlit permits changing a widget key before its widget is rendered.
pending = st.session_state.pop("workflow-pending-repository", None)
if pending is not None:
    st.session_state["workflow-source"] = pending
    st.session_state.pop("workflow-url", None)
    st.session_state.pop("workflow-url-value", None)

source = st.session_state.get("selected-workflow", initial_source)
choosing_workflow = st.session_state.get("choosing-workflow", False)
if choosing_workflow:
    repository_col, version_col = st.columns([3, 1], vertical_alignment="bottom")
    if "workflow-source" not in st.session_state and source:
        st.session_state["workflow-source"] = _github_repository(source) or source
    with repository_col:
        source = repository_picker(
            repositories, initial=initial_repo or initial_source, key="workflow"
        )
repo = _github_repository(source) if source else None

if repo is None:
    heading.title("Deploy workflow")
    if source:
        st.error(
            "Enter a GitHub repository as owner/name or https://github.com/owner/name."
        )
    st.stop()

heading.title(f"Deploy workflow: [`{repo}`](https://github.com/{repo})")

auth = "auth" if gh.token else "anon"
initial_ref = bootstrap.get("ref") if repo == initial_repo else None
show_controls = choosing_workflow and st.session_state.get("choosing-version") == repo
ref = version_picker(
    initial_ref,
    gh.repo_ref_cache(repo),
    key=f"ref-picker-{repo}-{auth}",
    show_controls=show_controls,
)
if ref is None:
    deploy_slot.button("Deploy", key="deploy", disabled=True, width="stretch")
    st.stop()

if choosing_workflow:
    version_col.button(
        ref.name,
        key=f"choose-version-{repo}",
        width="stretch",
        on_click=st.session_state.update,
        args=({"choosing-version": None if show_controls else repo},),
    )
if repo not in repositories:
    repositories.append(repo)
st.session_state["selected-workflow"] = repo
if choosing_workflow and st.session_state["workflow-source"] != repo:
    st.session_state["workflow-pending-repository"] = repo
    st.rerun()


def start_zip_merge(fs: DeploymentFS, name: str, data: bytes):
    """Compare an uploaded zip with ``fs``; return whether to rerun the page."""
    try:
        incoming = archive.load(data)
    except archive.ArchiveError as error:
        st.error(str(error))
        return False
    st.session_state["merge"] = (name, diff_files(fs, incoming))
    return True


def _run_deploy(gh: GitHub, repo: str, ref: Ref):
    """Deploy inside the click callback so the app is busy while fetching."""
    with st.spinner("Deploying workflow..."):
        flush_spinner()
        try:
            deployment = deploy(repo, ref, gh)
        except (GitHubError, DeployError) as error:
            st.session_state["deploy-error"] = str(error)
            st.session_state.pop("deploy-result", None)
        else:
            result_key = f"{repo}@{ref.sha}"
            explorer = FileExplorer(
                key=f"file-view-{result_key}",
                store=deployment,
                on_zip=partial(start_zip_merge, deployment),
            )
            deployment.set_file_editors(
                partial(explorer.change_preview, args=("edit",))
            )
            st.session_state["deploy-result"] = {
                "key": result_key,
                "explorer": explorer,
            }
            st.session_state.pop("merge", None)
            st.session_state.pop("publish-branch", None)
            st.session_state.pop("publish-form-open", None)
            st.session_state.pop("deploy-error", None)


deploy_slot.button(
    "Deploy",
    key="deploy",
    disabled=not ref.sha,
    width="stretch",
    on_click=_run_deploy,
    args=(gh, repo, ref),
)
if st.session_state.get("deploy-error"):
    st.error(st.session_state["deploy-error"])
result = st.session_state.get("deploy-result")
if not result:
    st.stop()
    assert False
key: str = result["key"]
if key != f"{repo}@{ref.sha}":
    last_ref = key.split("@", 1)[-1]
    st.info(
        "The workflow ref has changed. "
        "Click the **Deploy** button to fetch the new version. "
        f"Or Select the ref {last_ref} again to continue"
    )
    st.stop()

explorer = result["explorer"]
fs: DeploymentFS = explorer.store
explorer.render(header="Browse deployed files")

config = fs.config_file()
config_suffix = suffix(config)
config_format = "yaml" if config_suffix == "yml" else config_suffix
schema_path = fs.schemas.infer(config)
config_editor = select_schema_edit(
    config_format,
    schema_config,
    fs.schemas.get(schema_path) if schema_path else None,
    edit_file=partial(explorer.change_preview, args=("edit",)),
)
edit_for(config, fs, key=f"config-{key}", editors={config_suffix: config_editor})

st.divider()
download_col, publish_col = [i.empty() for i in st.columns(2)]

file_name = (
    f"{repo.replace('/', '-')}-{(ref.sha[:7] or ref.name).replace('/', '-')}.zip"
)
if download_col.button(
    "Prepare download",
    key="prepare-download",
    width="stretch",
    help="Build the archive and replace this button with the download.",
):
    download_col.empty()
    download_col.download_button(
        "Download zip",
        data=archive.dump(fs.collect()),
        file_name=file_name,
        mime="application/zip",
        width="stretch",
    )
if not st.session_state.get("publish-form-open"):
    if publish_col.button(
        "Submit to GitHub",
        key="github-publish",
        width="stretch",
        disabled=not gh.token,
        help="Connect with a personal access token in the sidebar.",
    ):
        st.session_state["publish-form-open"] = True
if st.session_state.get("publish-form-open"):
    publish_form(fs, gh, repo, ref, publish_col, diff_files=diff_files)

head, files = st.session_state.get("merge", (None, {}))
if files:
    if isinstance(head, tuple) and len(head) == 3:
        repo, branch, sha = head
        label = f"{repo}@{branch}" + (f" ({sha[:7]})" if sha else "")
    else:
        label = f"upload {head}" if head else "upload"
    if render_merge(fs, f"Merge {label}", files) is None:
        st.session_state.pop("merge", None)
        st.rerun()
