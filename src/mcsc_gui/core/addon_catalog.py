"""
Which Modrinth projects fit a server: search, dependencies and updates.

Installed files are recognized by their hash, never by name, so the ones the user
copied by hand count too. Everything here only reads (blocking): the files are
changed by :func:`mcsc_gui.core.server_manager.install_addons` and
:func:`~mcsc_gui.core.server_manager.update_addons`.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from mcsc import Addon, MinecraftServer, ServerType
from mcsc.versions import minecraft_version

from mcsc_gui.core import modrinth
from mcsc_gui.core.modrinth import Channel, ModrinthError, ProjectVersion, SearchPage, VersionFile

logger = logging.getLogger(__name__)

PAGE_SIZE = 20
LOADERS: dict[ServerType, tuple[str, ...]] = {
    ServerType.FABRIC: ("fabric",),
    ServerType.FORGE: ("forge",),
    ServerType.PAPER: ("paper", "spigot", "bukkit"),
}
# Channels an installed file is updated from: never to a less stable one
UPDATE_CHANNELS: dict[Channel, tuple[Channel, ...]] = {
    Channel.RELEASE: (Channel.RELEASE,),
    Channel.BETA: (Channel.RELEASE, Channel.BETA),
    Channel.ALPHA: (Channel.RELEASE, Channel.BETA, Channel.ALPHA),
}


class UnknownServerVersionError(ModrinthError):
    """The Minecraft version of the server isn't known: nothing can be matched to it."""


class NoCompatibleVersionError(ModrinthError):
    """``names`` have no version for the server."""

    def __init__(self, names: Iterable[str]) -> None:
        self.names = ", ".join(names)
        super().__init__(f"no compatible version: {self.names}")


@dataclass(frozen=True)
class Target:
    """What a server can load."""

    loaders: tuple[str, ...]
    game_version: str
    plugins: bool

    def accepts(self, version: ProjectVersion) -> bool:
        return bool(version.loaders.intersection(self.loaders))

    def declared_by(self, version: ProjectVersion) -> bool:
        return self.game_version in version.game_versions


@dataclass(frozen=True)
class Installed:
    """An installed file found on Modrinth."""

    addon: Addon
    version: ProjectVersion
    sha512: str


@dataclass(frozen=True)
class PlanItem:
    """A file to install."""

    title: str
    version: ProjectVersion
    file: VersionFile
    dependency: bool = False
    undeclared: bool = False
    """The version doesn't say it supports the server's Minecraft version."""


@dataclass
class InstallPlan:
    """Files to install together, and what the user should know first."""

    items: list[PlanItem] = field(default_factory=list)
    conflicts: list[tuple[str, str]] = field(default_factory=list)
    """Titles of projects declared incompatible with each other."""
    external: list[str] = field(default_factory=list)
    """Required files that aren't on Modrinth."""

    @property
    def unstable(self) -> list[PlanItem]:
        return [i for i in self.items if i.version.channel is not Channel.RELEASE]

    @property
    def undeclared(self) -> list[PlanItem]:
        return [i for i in self.items if i.undeclared]

    @property
    def needs_confirmation(self) -> bool:
        return bool(len(self.items) > 1 or self.conflicts or self.external
                    or self.unstable or self.undeclared)


class UpdateState(StrEnum):
    AVAILABLE = "available"
    CURRENT = "current"
    NO_COMPATIBLE = "no_compatible"
    UNKNOWN = "unknown"
    """Not on Modrinth."""
    MANUAL = "manual"
    """There is a newer version, but the app can't tell which file replaces this one."""


@dataclass(frozen=True)
class AddonUpdate:
    addon: Addon
    state: UpdateState
    installed: ProjectVersion | None = None
    latest: ProjectVersion | None = None


@dataclass(frozen=True)
class UpdateStep:
    """Replace ``addon`` with ``plan.items[0]``; the other items are new dependencies."""

    addon: Addon
    installed: ProjectVersion
    plan: InstallPlan


@dataclass
class UpdatePlan:
    steps: list[UpdateStep] = field(default_factory=list)
    blocked: list[tuple[str, NoCompatibleVersionError]] = field(default_factory=list)
    """(file name, why it can't be updated)."""


# --------------------------------------------------------------- compatibility


def target(server: MinecraftServer) -> Target:
    """Loader and Minecraft version to look for. Raises :class:`UnknownServerVersionError`."""
    server_type = server.config.server_type
    game_version = minecraft_version(server.version or "")
    if server_type not in LOADERS or not game_version:
        raise UnknownServerVersionError(f"{server_type.label} {server.version!r}")
    return Target(LOADERS[server_type], game_version, server_type is ServerType.PAPER)


def pick_version(versions: Iterable[ProjectVersion]) -> ProjectVersion | None:
    """The newest release; a beta or an alpha only if there is nothing more stable."""
    ranked = sorted((v for v in versions if v.main_file is not None),
                    key=lambda v: v.published, reverse=True)
    for channel in Channel:
        for version in ranked:
            if version.channel is channel:
                return version
    return None


def search(server: MinecraftServer, query: str, *, offset: int = 0,
           any_version: bool = False) -> SearchPage:
    """Projects for the server. ``any_version`` ignores the Minecraft version they declare."""
    wanted = target(server)
    facets = [[f"project_type:{'plugin' if wanted.plugins else 'mod'}"],
              [f"categories:{loader}" for loader in wanted.loaders]]
    if not any_version:
        facets.append([f"versions:{wanted.game_version}"])
    if not wanted.plugins:
        facets += [["environment!=client_only"], ["environment!=singleplayer_only"]]
    return modrinth.search(query, facets, offset=offset, limit=PAGE_SIZE)


# ------------------------------------------------------------------- installed


def identify(addons: Iterable[Addon]) -> list[Installed]:
    """The installed files that are on Modrinth."""
    hashes: list[tuple[Addon, str]] = []
    for addon in addons:
        try:
            hashes.append((addon, modrinth.file_hash(addon.path)))
        except OSError as e:  # removed or locked meanwhile
            logger.warning(f"Can't read {addon.filename!r}: {e}")
    found = modrinth.versions_by_hash(h for _addon, h in hashes)
    return [Installed(addon, found[h], h) for addon, h in hashes if h in found]


def installed_projects(server: MinecraftServer) -> set[str]:
    """Ids of the projects installed on the server."""
    return {i.version.project_id for i in identify(server.list_addons())}


# ---------------------------------------------------------------- dependencies


class _Resolver:
    """Adds the required projects that are missing, at any depth."""

    def __init__(self, wanted: Target, installed: list[Installed], any_version: bool) -> None:
        self.target = wanted
        self.installed = installed
        self.installed_ids = {i.version.project_id for i in installed}
        self.any_version = any_version
        self._picked: dict[str, ProjectVersion | None] = {}

    def pick(self, project_id: str) -> ProjectVersion | None:
        """The version of a project to install, ``None`` if none fits."""
        if project_id not in self._picked:
            self._picked[project_id] = self._pick(project_id)
        return self._picked[project_id]

    def _pick(self, project_id: str) -> ProjectVersion | None:
        wanted = self.target
        try:
            found = pick_version(modrinth.project_versions(
                project_id, wanted.loaders, wanted.game_version))
            if found is None and self.any_version:
                found = pick_version(modrinth.project_versions(project_id, wanted.loaders))
        except modrinth.ModrinthNotFoundError:
            return None
        return found

    def _exact(self, version_id: str) -> ProjectVersion | None:
        try:
            return modrinth.version(version_id)
        except modrinth.ModrinthNotFoundError:
            return None

    def resolve(self, root: ProjectVersion) -> InstallPlan:
        """``root`` and what it needs. Raises :class:`NoCompatibleVersionError`."""
        chosen: dict[str, ProjectVersion] = {root.project_id: root}
        missing: list[str] = []
        external: list[str] = []
        queue = [root]
        while queue:
            for dep in queue.pop(0).dependencies:
                if dep.type != "required":
                    continue
                project_id, version = dep.project_id, None
                if project_id in self.installed_ids or project_id in chosen:
                    continue
                if dep.version_id:
                    version = self._exact(dep.version_id)
                    project_id = project_id or (version.project_id if version else None)
                if project_id is None:
                    external.append(dep.filename or dep.version_id or "?")
                    continue
                if project_id in self.installed_ids or project_id in chosen:
                    continue
                if version is None or version.main_file is None or not (
                        self.target.accepts(version) and self.target.declared_by(version)):
                    version = self.pick(project_id)
                if version is None:
                    missing.append(project_id)
                    continue
                chosen[project_id] = version
                queue.append(version)

        conflicts = self._conflicts(chosen)
        titles = modrinth.project_titles(
            [*chosen, *missing, *(p for pair in conflicts for p in pair)])
        if missing:
            raise NoCompatibleVersionError(titles.get(p, p) for p in dict.fromkeys(missing))
        items = [PlanItem(titles.get(p, v.main_file.filename), v, v.main_file,
                          dependency=v is not root, undeclared=not self.target.declared_by(v))
                 for p, v in chosen.items()]
        return InstallPlan(items, [(titles.get(a, a), titles.get(b, b)) for a, b in conflicts],
                           list(dict.fromkeys(external)))

    def _conflicts(self, chosen: dict[str, ProjectVersion]) -> list[tuple[str, str]]:
        """Incompatible projects, among the new ones and between new and installed ones."""
        # An updated project counts with its new version only
        present = {i.version.project_id: i.version for i in self.installed} | chosen
        pairs = []
        for project_id, version in present.items():
            for dep in version.dependencies:
                other = dep.project_id
                if dep.type != "incompatible" or other not in present or other == project_id:
                    continue
                if dep.version_id and present[other].id != dep.version_id:
                    continue  # only that version is incompatible
                if (project_id in chosen or other in chosen) \
                        and (other, project_id) not in pairs:
                    pairs.append((project_id, other))
        return pairs


def plan_install(server: MinecraftServer, project_id: str, *,
                 any_version: bool = False) -> InstallPlan:
    """What installing a project implies.

    Raises :class:`NoCompatibleVersionError` if the project, or one it requires, has
    no version for the server.
    """
    wanted = target(server)
    resolver = _Resolver(wanted, identify(server.list_addons()), any_version)
    root = resolver.pick(project_id)
    if root is None:
        raise NoCompatibleVersionError(
            [modrinth.project_titles([project_id]).get(project_id, project_id)])
    return resolver.resolve(root)


# --------------------------------------------------------------------- updates


def _state(item: Installed, latest: ProjectVersion | None, wanted: Target,
           copies: int) -> UpdateState:
    installed = item.version
    if latest is None:
        return UpdateState.NO_COMPATIBLE
    # Modrinth answers with the latest version *for this Minecraft version*, which can be
    # older than the installed one: that's never an update
    if latest.id == installed.id or latest.published <= installed.published:
        return UpdateState.CURRENT if wanted.declared_by(installed) else UpdateState.NO_COMPATIBLE
    main = installed.main_file
    if latest.main_file is None or main is None or main.sha512 != item.sha512 or copies > 1:
        return UpdateState.MANUAL
    return UpdateState.AVAILABLE


def check_updates(server: MinecraftServer) -> list[AddonUpdate]:
    """State of every installed file, in at most 4 requests."""
    wanted = target(server)
    addons = server.list_addons()
    known = {i.addon.filename: i for i in identify(addons)}
    copies = Counter(i.version.project_id for i in known.values())
    latest: dict[str, ProjectVersion] = {}
    for channel, channels in UPDATE_CHANNELS.items():
        latest |= modrinth.latest_by_hash(
            [i.sha512 for i in known.values() if i.version.channel is channel],
            wanted.loaders, wanted.game_version, channels)

    updates = []
    for addon in addons:
        item = known.get(addon.filename)
        if item is None:
            updates.append(AddonUpdate(addon, UpdateState.UNKNOWN))
            continue
        newer = latest.get(item.sha512)
        updates.append(AddonUpdate(
            addon, _state(item, newer, wanted, copies[item.version.project_id]),
            item.version, newer))
    return updates


def plan_updates(server: MinecraftServer, updates: Iterable[AddonUpdate]) -> UpdatePlan:
    """What installing ``updates`` implies (a new version may require new projects)."""
    resolver = _Resolver(target(server), identify(server.list_addons()), any_version=False)
    result = UpdatePlan()
    for update in updates:
        if update.state is not UpdateState.AVAILABLE:
            continue
        try:
            plan = resolver.resolve(update.latest)
        except NoCompatibleVersionError as e:
            result.blocked.append((update.addon.filename, e))
        else:
            result.steps.append(UpdateStep(update.addon, update.installed, plan))
    return result
