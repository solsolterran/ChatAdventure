from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import random
from typing import Any


RECENT_SCENE_LIMIT = 12
INVALID_ACTION_TEXT = "That action is not available right now."


@dataclass(frozen=True)
class ActionDef:
    command: str
    result_text: str
    requirements: dict[str, Any] | None = None
    effects: dict[str, Any] | None = None
    ends_scene: bool = False
    forced_ending: str | None = None


@dataclass(frozen=True)
class SceneDef:
    id: str
    intro_text: str
    actions: tuple[ActionDef, ...] = ()
    requirements: dict[str, Any] | None = None
    weight: int = 1


@dataclass(frozen=True)
class AdventureTemplate:
    name: str
    scenes: tuple[SceneDef, ...]
    scenes_by_id: dict[str, SceneDef]
    scene_groups: tuple[tuple[SceneDef, ...], ...]
    group_index_by_scene_id: dict[str, int]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AdventureTemplate":
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("Template name is required")

        raw_scenes = data.get("scenes")
        if not isinstance(raw_scenes, list) or not raw_scenes:
            raise ValueError("Template scenes must be a non-empty list")

        scenes: list[SceneDef] = []
        scenes_by_id: dict[str, SceneDef] = {}

        for raw_scene in raw_scenes:
            scene = scene_from_dict(raw_scene)
            if scene.id in scenes_by_id:
                raise ValueError(f"Duplicate scene id: {scene.id}")
            scenes.append(scene)
            scenes_by_id[scene.id] = scene

        scene_groups = build_scene_groups(data.get("progression"), scenes, scenes_by_id)
        group_index_by_scene_id = {
            scene.id: group_index
            for group_index, scene_group in enumerate(scene_groups)
            for scene in scene_group
        }

        return cls(
            name=name,
            scenes=tuple(scenes),
            scenes_by_id=scenes_by_id,
            scene_groups=scene_groups,
            group_index_by_scene_id=group_index_by_scene_id,
        )


@dataclass
class TurnResult:
    text: str
    scene_changed: bool = False
    game_finished: bool = False
    new_scene_intro: str | None = None


@dataclass
class AdventureRun:
    engine: "AdventureEngine"
    template: AdventureTemplate
    rng: random.Random
    recent_scene_ids: set[str]
    flags: set[str] = field(default_factory=set)
    progress_index: int = 0
    current_scene: SceneDef | None = None
    completed_actions: set[str] = field(default_factory=set)
    visited_scene_ids: list[str] = field(default_factory=list)
    ending_id: str | None = None
    finished: bool = False

    def begin(self) -> None:
        self.flags = set()
        self.progress_index = 0
        self.completed_actions = set()
        self.visited_scene_ids = []
        self.ending_id = None
        self.finished = False
        progress_index, scene = self.select_scene_from_progress(0)
        self.progress_index = progress_index
        self.current_scene = scene
        self.record_scene_visit(self.current_scene)
        if is_ending_scene(scene):
            self.ending_id = scene.id
            self.finished = True
            self.engine.remember_finished_run(self.visited_scene_ids)

    def describe_current_scene(self) -> str:
        if self.current_scene is None:
            return ""
        lines = [self.current_scene.intro_text]
        action_block = self.describe_current_actions()
        if action_block:
            lines.append(action_block)
        return "\n".join(lines)

    def describe_current_actions(self) -> str:
        available_actions = self.available_actions()
        lines: list[str] = []
        if len(available_actions) == 1 and available_actions[0].ends_scene and self.completed_actions:
            lines.append("You have done everything useful here.")
        if available_actions:
            lines.append("Choices:")
            for action in available_actions:
                lines.append(f"- {action.command}")
        return "\n".join(lines)

    def available_actions(self) -> list[ActionDef]:
        if self.current_scene is None or self.finished:
            return []
        actions: list[ActionDef] = []
        for action in self.current_scene.actions:
            normalized_command = normalize_command(action.command)
            if normalized_command in self.completed_actions:
                continue
            if requirements_met(action.requirements, self.flags, self.completed_actions):
                actions.append(action)
        return actions

    def available_commands(self) -> list[str]:
        return [action.command for action in self.available_actions()]

    def choose(self, raw_command: str) -> TurnResult:
        if self.finished:
            raise ValueError("The run is already finished")

        command = normalize_command(raw_command)
        chosen_action: ActionDef | None = None
        for action in self.available_actions():
            if normalize_command(action.command) == command:
                chosen_action = action
                break

        if chosen_action is None:
            raise ValueError(INVALID_ACTION_TEXT)

        self.completed_actions.add(normalize_command(chosen_action.command))
        apply_effects(chosen_action.effects, self.flags)

        if chosen_action.forced_ending:
            ending_scene = self.scene_by_id(chosen_action.forced_ending)
            self.progress_index = self.template.group_index_by_scene_id[ending_scene.id]
            self.current_scene = ending_scene
            self.ending_id = ending_scene.id
            self.finished = True
            self.record_scene_visit(ending_scene)
            self.engine.remember_finished_run(self.visited_scene_ids)
            return TurnResult(
                text=chosen_action.result_text,
                scene_changed=True,
                game_finished=True,
                new_scene_intro=ending_scene.intro_text,
            )

        if chosen_action.ends_scene:
            return self.advance_after_scene(chosen_action.result_text)

        return TurnResult(text=chosen_action.result_text)

    def advance_after_scene(self, result_text: str) -> TurnResult:
        self.completed_actions = set()
        progress_index, next_scene = self.select_scene_from_progress(self.progress_index + 1)
        self.progress_index = progress_index
        self.current_scene = next_scene
        self.record_scene_visit(next_scene)

        if is_ending_scene(next_scene):
            self.ending_id = next_scene.id
            self.finished = True
            self.engine.remember_finished_run(self.visited_scene_ids)
            return TurnResult(
                text=result_text,
                scene_changed=True,
                game_finished=True,
                new_scene_intro=next_scene.intro_text,
            )

        return TurnResult(
            text=result_text,
            scene_changed=True,
            game_finished=False,
            new_scene_intro=next_scene.intro_text,
        )

    def select_scene_from_progress(self, start_index: int) -> tuple[int, SceneDef]:
        for progress_index in range(start_index, len(self.template.scene_groups)):
            candidates = [
                scene
                for scene in self.template.scene_groups[progress_index]
                if requirements_met(scene.requirements, self.flags, set())
            ]
            if candidates:
                chosen_scene = weighted_scene_choice(candidates, self.rng, self.recent_scene_ids)
                return (progress_index, chosen_scene)
        raise RuntimeError("No eligible scenes remain in progression")

    def scene_by_id(self, scene_id: str) -> SceneDef:
        try:
            return self.template.scenes_by_id[scene_id]
        except KeyError as exc:
            raise RuntimeError(f"Unknown scene id: {scene_id}") from exc

    def record_scene_visit(self, scene: SceneDef) -> None:
        self.visited_scene_ids.append(scene.id)


class AdventureEngine:
    def __init__(self, template: AdventureTemplate, recent_limit: int = RECENT_SCENE_LIMIT) -> None:
        self.template = template
        self.recent_scene_ids = deque(maxlen=recent_limit)

    def new_run(self, seed: int | None = None) -> AdventureRun:
        run = AdventureRun(
            engine=self,
            template=self.template,
            rng=random.Random(seed),
            recent_scene_ids=set(self.recent_scene_ids),
        )
        run.begin()
        return run

    def remember_finished_run(self, scene_ids: list[str]) -> None:
        for scene_id in scene_ids:
            self.recent_scene_ids.append(scene_id)


def scene_from_dict(data: dict[str, Any]) -> SceneDef:
    scene_id = str(data.get("id") or "").strip()
    intro_text = str(data.get("intro_text") or "").strip()
    raw_actions = data.get("actions") or []
    requirements = copy_mapping(data.get("requirements"))
    weight = int(data.get("weight", 1))

    if not scene_id:
        raise ValueError("Scene id is required")
    if not intro_text:
        raise ValueError(f"Scene {scene_id} is missing intro_text")
    if not isinstance(raw_actions, list):
        raise ValueError(f"Scene {scene_id} actions must be a list")

    actions = tuple(action_from_dict(item) for item in raw_actions)
    if actions and not any(action.ends_scene or action.forced_ending for action in actions):
        raise ValueError(f"Scene {scene_id} must have an exit or forced ending action")
    return SceneDef(
        id=scene_id,
        intro_text=intro_text,
        actions=actions,
        requirements=requirements,
        weight=max(1, weight),
    )


def build_scene_groups(
    raw_progression: Any,
    scenes: list[SceneDef],
    scenes_by_id: dict[str, SceneDef],
) -> tuple[tuple[SceneDef, ...], ...]:
    if raw_progression is None:
        scene_groups = tuple((scene,) for scene in scenes)
    else:
        if not isinstance(raw_progression, list) or not raw_progression:
            raise ValueError("Template progression must be a non-empty list")
        used_scene_ids: set[str] = set()
        groups: list[tuple[SceneDef, ...]] = []
        for raw_group in raw_progression:
            scene_ids = progression_group_ids(raw_group)
            group: list[SceneDef] = []
            for scene_id in scene_ids:
                try:
                    scene = scenes_by_id[scene_id]
                except KeyError as exc:
                    raise ValueError(f"Unknown scene id in progression: {scene_id}") from exc
                if scene_id in used_scene_ids:
                    raise ValueError(f"Scene appears more than once in progression: {scene_id}")
                used_scene_ids.add(scene_id)
                group.append(scene)
            groups.append(tuple(group))
        missing_scene_ids = [scene.id for scene in scenes if scene.id not in used_scene_ids]
        if missing_scene_ids:
            raise ValueError(
                "Progression is missing scenes: " + ", ".join(missing_scene_ids)
            )
        scene_groups = tuple(groups)

    validate_scene_groups(scene_groups)
    return scene_groups


def progression_group_ids(raw_group: Any) -> tuple[str, ...]:
    if isinstance(raw_group, str):
        scene_ids = [raw_group]
    elif isinstance(raw_group, list) and raw_group:
        scene_ids = raw_group
    else:
        raise ValueError("Each progression group must be a scene id or a non-empty list of scene ids")

    normalized_ids: list[str] = []
    for item in scene_ids:
        scene_id = str(item or "").strip()
        if not scene_id:
            raise ValueError("Progression scene ids must be non-empty strings")
        normalized_ids.append(scene_id)
    return tuple(normalized_ids)


def validate_scene_groups(scene_groups: tuple[tuple[SceneDef, ...], ...]) -> None:
    if not scene_groups:
        raise ValueError("Template progression must include at least one group")

    saw_ending_group = False
    ending_count = 0
    for scene_group in scene_groups:
        if not scene_group:
            raise ValueError("Template progression groups must not be empty")

        group_has_ending = any(is_ending_scene(scene) for scene in scene_group)
        group_has_playable = any(not is_ending_scene(scene) for scene in scene_group)

        if group_has_ending and group_has_playable:
            raise ValueError("Progression groups cannot mix ending scenes with playable scenes")
        if group_has_ending:
            saw_ending_group = True
            ending_count += len(scene_group)
        elif saw_ending_group:
            raise ValueError("Playable scenes cannot appear after ending scenes in progression")

    if ending_count == 0:
        raise ValueError("Template must include at least one ending scene")


def is_ending_scene(scene: SceneDef) -> bool:
    return not scene.actions


def action_from_dict(data: dict[str, Any]) -> ActionDef:
    command = str(data.get("command") or "").strip()
    result_text = str(data.get("result_text") or "").strip()
    if not command:
        raise ValueError("Action command is required")
    if not result_text:
        raise ValueError(f"Action {command!r} is missing result_text")
    return ActionDef(
        command=command,
        result_text=result_text,
        requirements=copy_mapping(data.get("requirements")),
        effects=copy_mapping(data.get("effects")),
        ends_scene=bool(data.get("ends_scene", False)),
        forced_ending=str(data.get("forced_ending") or "").strip() or None,
    )


def copy_mapping(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Expected a mapping")
    return dict(value)


def normalize_command(text: str) -> str:
    return " ".join(str(text or "").strip().lower().split())


def requirements_met(
    requirements: dict[str, Any] | None,
    flags: set[str],
    completed_actions: set[str],
) -> bool:
    if not requirements:
        return True

    flags_all = [str(item).strip() for item in requirements.get("flags_all", [])]
    flags_not = [str(item).strip() for item in requirements.get("flags_not", [])]
    actions_all = [normalize_command(item) for item in requirements.get("actions_all", [])]
    actions_not = [normalize_command(item) for item in requirements.get("actions_not", [])]

    if any(flag and flag not in flags for flag in flags_all):
        return False
    if any(flag and flag in flags for flag in flags_not):
        return False
    if any(action and action not in completed_actions for action in actions_all):
        return False
    if any(action and action in completed_actions for action in actions_not):
        return False
    return True


def apply_effects(
    effects: dict[str, Any] | None,
    flags: set[str],
) -> None:
    if not effects:
        return

    for flag in effects.get("set_flags", []) or []:
        clean_flag = str(flag).strip()
        if clean_flag:
            flags.add(clean_flag)

    for flag in effects.get("clear_flags", []) or []:
        clean_flag = str(flag).strip()
        if clean_flag:
            flags.discard(clean_flag)


def weighted_scene_choice(
    scenes: list[SceneDef],
    rng: random.Random,
    recent_scene_ids: set[str],
) -> SceneDef:
    nonrecent_scenes = [scene for scene in scenes if scene.id not in recent_scene_ids]
    if nonrecent_scenes:
        scenes = nonrecent_scenes

    weighted_scenes: list[tuple[SceneDef, int]] = []
    for scene in scenes:
        weight = scene.weight
        weighted_scenes.append((scene, weight))

    total_weight = sum(weight for _, weight in weighted_scenes)
    roll = rng.randint(1, total_weight)
    running_total = 0
    for scene, weight in weighted_scenes:
        running_total += weight
        if roll <= running_total:
            return scene
    return weighted_scenes[-1][0]


def build_sample_engine() -> AdventureEngine:
    return AdventureEngine(AdventureTemplate.from_dict(SAMPLE_TEMPLATE_DATA))


def run_cli() -> None:
    engine = build_sample_engine()
    print(f"Loaded adventure: {engine.template.name}")

    while True:
        run = engine.new_run()
        print()
        print(run.describe_current_scene())

        while not run.finished:
            command = read_line("> ")
            if command is None:
                print("Goodbye.")
                return
            command = command.strip()
            if not command:
                continue
            normalized = normalize_command(command)
            if normalized in {"quit", "exit"}:
                print("Goodbye.")
                return
            try:
                result = run.choose(command)
            except ValueError as exc:
                print(str(exc))
                print("Choices:")
                for action_command in run.available_commands():
                    print(f"- {action_command}")
                continue

            print(result.text)
            if result.new_scene_intro:
                print()
                print(run.describe_current_scene())

            if result.game_finished:
                break

            if not result.scene_changed:
                print(run.describe_current_actions())

        print()
        if run.ending_id:
            print(f"Ending: {run.ending_id}")
        play_again = read_line("Play again? [y/N] ")
        if play_again is None:
            print("Goodbye.")
            return
        play_again = play_again.strip().lower()
        if play_again != "y":
            break


def read_line(prompt: str) -> str | None:
    try:
        return input(prompt)
    except EOFError:
        return None
    except KeyboardInterrupt:
        print()
        return None


SAMPLE_TEMPLATE_DATA = {
    "name": "Escape the Cursed Manor",
    "progression": [
        ["intro_locked_room", "intro_garden_shed"],
        ["early_portrait_hall", "early_greenhouse"],
        ["early_groundskeeper", "early_broken_stairs"],
        ["mid_library", "mid_pantry"],
        ["mid_ghost_nursery", "mid_basement_door"],
        ["mid_records_room", "mid_servant_tunnel"],
        ["late_front_gate", "late_tunnel_route", "late_ghost_route", "late_window_descent"],
        "late_setup_common",
        ["climax_hound_chase", "climax_river_crossing", "climax_ghost_door"],
        [
            "ending_secret_release",
            "ending_clean_escape",
            "ending_hard_escape",
            "ending_caught_at_dawn",
            "ending_lost_in_darkness",
            "ending_taken_by_ghost",
        ],
    ],
    "scenes": [
        {
            "id": "intro_locked_room",
            "weight": 2,
            "intro_text": "You wake in a locked room. There is a desk, a painting, and a locked door.",
            "actions": [
                {
                    "command": "search desk",
                    "result_text": "You find a small brass key in the desk drawer.",
                    "effects": {"set_flags": ["has_key"]},
                },
                {
                    "command": "look at painting",
                    "result_text": "Behind the painting you find a note: 'Do not trust the groundskeeper.'",
                    "effects": {"set_flags": ["saw_note"]},
                },
                {
                    "command": "unlock door",
                    "result_text": "The key turns. You step into the manor hallway.",
                    "requirements": {"flags_all": ["has_key"]},
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "intro_garden_shed",
            "intro_text": "You wake in a cold garden shed. A shelf leans over a crate beside the door.",
            "actions": [
                {
                    "command": "search shelf",
                    "result_text": "You find an old lantern and manage to light it.",
                    "effects": {"set_flags": ["lit_lantern"]},
                },
                {
                    "command": "open crate",
                    "result_text": "Inside the crate is a rusted ring of keys. One should fit the shed door.",
                    "effects": {"set_flags": ["has_key"]},
                },
                {
                    "command": "leave shed",
                    "result_text": "You slip out of the shed and into the overgrown grounds.",
                    "requirements": {"flags_all": ["has_key"]},
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "early_portrait_hall",
            "intro_text": "A narrow hall is lined with stern portraits and a stairwell heading down.",
            "actions": [
                {
                    "command": "study portraits",
                    "result_text": "One portrait has the same crest as the brass key. You remember the shape.",
                    "effects": {"set_flags": ["family_crest"]},
                },
                {
                    "command": "listen at stairwell",
                    "result_text": "You hear slow footsteps below and steady your breathing.",
                },
                {
                    "command": "go downstairs",
                    "result_text": "You descend toward the lower halls.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "early_greenhouse",
            "intro_text": "A cracked greenhouse glows faintly in the rain. Herbs hang from the beams.",
            "actions": [
                {
                    "command": "gather herbs",
                    "result_text": "You gather a few dry herbs and tuck them away.",
                    "effects": {"set_flags": ["has_herbs"]},
                },
                {
                    "command": "inspect glass",
                    "result_text": "You spot footprints outside leading back toward the manor.",
                    "effects": {"set_flags": ["saw_tracks"]},
                },
                {
                    "command": "leave greenhouse",
                    "result_text": "You head back toward the main house.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "early_groundskeeper",
            "intro_text": "An old groundskeeper blocks the corridor with a lantern and a shovel.",
            "actions": [
                {
                    "command": "talk calmly",
                    "result_text": "He lowers the shovel a little and points you toward the service wing.",
                    "effects": {"set_flags": ["met_groundskeeper"]},
                },
                {
                    "command": "accuse groundskeeper",
                    "result_text": "He stiffens and keeps his distance. The air turns tense.",
                },
                {
                    "command": "move on",
                    "result_text": "You edge past him and continue deeper into the manor.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "early_broken_stairs",
            "intro_text": "A broken stairwell drops into darkness. A narrow crawlspace runs beside it.",
            "actions": [
                {
                    "command": "inspect crawlspace",
                    "result_text": "You find a mark showing that a tunnel connects to the old cellars.",
                    "effects": {"set_flags": ["knows_tunnel"]},
                },
                {
                    "command": "jump down",
                    "result_text": "The landing hurts, but you stay on your feet.",
                },
                {
                    "command": "keep moving",
                    "result_text": "You follow the corridor past the broken stairs.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "mid_library",
            "intro_text": "Dusty shelves fill the library. A map cabinet sits under a boarded window.",
            "actions": [
                {
                    "command": "read map",
                    "result_text": "A faded estate map confirms there is a tunnel beneath the chapel.",
                    "effects": {"set_flags": ["knows_tunnel"]},
                },
                {
                    "command": "search cabinet",
                    "result_text": "You find travel biscuits wrapped in paper.",
                    "effects": {"set_flags": ["has_food"]},
                },
                {
                    "command": "leave library",
                    "result_text": "You leave the library before the boards start shaking again.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "mid_pantry",
            "intro_text": "The pantry smells of damp wood and stale flour. Something scratches in the wall.",
            "actions": [
                {
                    "command": "take food",
                    "result_text": "You grab what food is still dry enough to carry.",
                    "effects": {"set_flags": ["has_food"]},
                },
                {
                    "command": "check wall",
                    "result_text": "The scratching stops. A hidden vent is just large enough to squeeze through.",
                    "effects": {"set_flags": ["found_vent"]},
                },
                {
                    "command": "leave pantry",
                    "result_text": "You slip back into the corridor.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "mid_ghost_nursery",
            "intro_text": "A nursery door creaks open by itself. A pale figure waits beside an empty cradle.",
            "actions": [
                {
                    "command": "hold up lantern",
                    "result_text": "The figure recoils from the light and whispers a warning about the front gate.",
                    "requirements": {"flags_all": ["lit_lantern"]},
                    "effects": {"set_flags": ["saw_ghost"]},
                },
                {
                    "command": "listen quietly",
                    "result_text": "The whisper mentions a bargain and the river tunnel below.",
                    "effects": {"set_flags": ["saw_ghost"]},
                },
                {
                    "command": "leave nursery",
                    "result_text": "You back out of the nursery and shut the door.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "mid_basement_door",
            "intro_text": "A heavy basement door bars the way. Water runs from beneath it.",
            "actions": [
                {
                    "command": "use brass key",
                    "result_text": "The brass key fits. Beyond the door is a flooded cellar passage.",
                    "requirements": {"flags_all": ["has_key"]},
                    "effects": {"set_flags": ["knows_tunnel"]},
                },
                {
                    "command": "force door",
                    "result_text": "The wood splinters with a crash that echoes through the manor.",
                },
                {
                    "command": "move on",
                    "result_text": "You leave the basement door behind and head toward the chapel wing.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "mid_records_room",
            "intro_text": "Stacks of estate ledgers cover a long table. Wax seals litter the floor.",
            "actions": [
                {
                    "command": "read ledger",
                    "result_text": "The ledgers show the groundskeeper tried to seal the manor shut, not trap people inside.",
                    "effects": {"set_flags": ["knows_groundskeeper_truth"]},
                },
                {
                    "command": "take lamp oil",
                    "result_text": "You pour the last lamp oil into your lantern pack.",
                    "effects": {"set_flags": ["lit_lantern"]},
                },
                {
                    "command": "leave records room",
                    "result_text": "You leave the ledgers scattered behind you.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "mid_servant_tunnel",
            "intro_text": "A narrow servant tunnel runs under the chapel. Fresh rubble blocks part of the path.",
            "requirements": {"flags_all": ["knows_tunnel"]},
            "actions": [
                {
                    "command": "clear rubble",
                    "result_text": "You clear enough rubble to make the tunnel passable.",
                    "effects": {"set_flags": ["tunnel_open"]},
                },
                {
                    "command": "search floor",
                    "result_text": "You find a dropped charm that steadies your nerves.",
                    "effects": {"set_flags": ["found_charm"]},
                },
                {
                    "command": "leave tunnel",
                    "result_text": "You continue toward the lower escape routes.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "late_front_gate",
            "intro_text": "The front gate is chained but within reach. The grounds outside are open and exposed.",
            "requirements": {"flags_all": ["has_key"]},
            "actions": [
                {
                    "command": "pick the right key",
                    "result_text": "The chain snaps free and the gate opens a crack.",
                    "effects": {"set_flags": ["front_gate_open"]},
                },
                {
                    "command": "watch the grounds",
                    "result_text": "You wait for the patrol hounds to move past.",
                },
                {
                    "command": "take the gate route",
                    "result_text": "You commit to the front gate route.",
                    "requirements": {"flags_all": ["front_gate_open"]},
                    "effects": {"set_flags": ["route_surface"]},
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "late_tunnel_route",
            "intro_text": "The tunnel mouth opens beside a dry riverbed. Cold air rushes out of the dark.",
            "requirements": {"flags_all": ["knows_tunnel"]},
            "actions": [
                {
                    "command": "mark the wall",
                    "result_text": "You mark the wall so you can find your way back if needed.",
                    "effects": {"set_flags": ["marked_tunnel"]},
                },
                {
                    "command": "steady yourself",
                    "result_text": "You breathe slowly and prepare for the crossing.",
                },
                {
                    "command": "take the tunnel route",
                    "result_text": "You lower yourself into the tunnel and move forward.",
                    "effects": {"set_flags": ["route_tunnel"]},
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "late_ghost_route",
            "intro_text": "The ghost waits by a broken shrine and offers you one clear path out for a price.",
            "requirements": {"flags_all": ["saw_ghost"]},
            "actions": [
                {
                    "command": "accept bargain",
                    "result_text": "You accept the bargain. The ghost points you toward a hidden door.",
                    "effects": {"set_flags": ["bargained_with_ghost"]},
                },
                {
                    "command": "refuse bargain",
                    "result_text": "The ghost drifts back, displeased. The air turns icy.",
                },
                {
                    "command": "take hidden door",
                    "result_text": "You step through the hidden door and commit to the ghost's path.",
                    "requirements": {"flags_all": ["bargained_with_ghost"]},
                    "effects": {"set_flags": ["route_ghost"]},
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "late_window_descent",
            "intro_text": "A high window is your last clear route. The drop below looks brutal but possible.",
            "actions": [
                {
                    "command": "tie a rope",
                    "result_text": "You knot together old drapes to make a rough rope.",
                    "effects": {"set_flags": ["has_rope"]},
                },
                {
                    "command": "test the drop",
                    "result_text": "Loose stones break away and rattle into the courtyard below.",
                },
                {
                    "command": "take window route",
                    "result_text": "You climb through the window and start your descent.",
                    "effects": {"set_flags": ["route_surface"]},
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "late_setup_common",
            "intro_text": "The exit route narrows. You have a moment to prepare before the final push.",
            "actions": [
                {
                    "command": "check supplies",
                    "result_text": "You sort what little you have left and keep only what matters.",
                },
                {
                    "command": "calm yourself",
                    "result_text": "You steady your breathing and focus on the final stretch.",
                },
                {
                    "command": "move into final stretch",
                    "result_text": "There is no more time to wait.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "climax_hound_chase",
            "intro_text": "The hounds catch your scent and thunder after you through the dark grounds.",
            "requirements": {"flags_all": ["route_surface"]},
            "actions": [
                {
                    "command": "throw food",
                    "result_text": "You throw your food behind you. The hounds slow just long enough.",
                    "requirements": {"flags_all": ["has_food"]},
                    "effects": {"clear_flags": ["has_food"]},
                },
                {
                    "command": "sprint for the wall",
                    "result_text": "You push through the pain and lunge for the outer wall.",
                },
                {
                    "command": "make final escape",
                    "result_text": "You commit to the final break for freedom.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "climax_river_crossing",
            "intro_text": "The tunnel ends at an underground river. The current is fast and black.",
            "requirements": {"flags_all": ["route_tunnel"]},
            "actions": [
                {
                    "command": "use marked wall",
                    "result_text": "The marks keep you from stepping into the deepest water.",
                    "requirements": {"flags_all": ["marked_tunnel"]},
                },
                {
                    "command": "rush the crossing",
                    "result_text": "You leap too early, vanish under the current, and never reach the far side.",
                    "forced_ending": "ending_lost_in_darkness",
                },
                {
                    "command": "cross carefully",
                    "result_text": "You edge across the stone shelf and reach the far bank.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "climax_ghost_door",
            "intro_text": "The hidden door opens into a moonlit passage. The ghost waits for you to keep your word.",
            "requirements": {"flags_all": ["route_ghost"]},
            "actions": [
                {
                    "command": "keep your word",
                    "result_text": "You place the charm on the shrine and the passage opens fully.",
                    "effects": {"set_flags": ["kept_bargain"]},
                },
                {
                    "command": "break the bargain",
                    "result_text": "The ghost screams, the door slams shut, and the darkness takes you.",
                    "forced_ending": "ending_taken_by_ghost",
                },
                {
                    "command": "step through passage",
                    "result_text": "You step into the last stretch of open air.",
                    "ends_scene": True,
                },
            ],
        },
        {
            "id": "ending_secret_release",
            "intro_text": "You leave the manor with the ghost's blessing. The gates stay open behind you for the first time in years.",
            "requirements": {"flags_all": ["route_ghost", "kept_bargain"]},
            "actions": [],
        },
        {
            "id": "ending_clean_escape",
            "intro_text": "You escape the manor before dawn with only a few scratches and a clear path behind you.",
            "requirements": {"flags_all": ["route_surface"]},
            "actions": [],
        },
        {
            "id": "ending_hard_escape",
            "intro_text": "You escape the manor exhausted and soaked, but you do escape.",
            "requirements": {"flags_all": ["route_tunnel"]},
            "actions": [],
        },
        {
            "id": "ending_caught_at_dawn",
            "intro_text": "Dawn breaks over the manor as your strength gives out. By sunrise, the house has claimed you again.",
            "actions": [],
        },
        {
            "id": "ending_lost_in_darkness",
            "intro_text": "The river pulls you into the dark and the manor keeps your name forever.",
            "actions": [],
        },
        {
            "id": "ending_taken_by_ghost",
            "intro_text": "You break the bargain and the ghost seals the hidden passage behind you.",
            "actions": [],
        },
    ],
}


if __name__ == "__main__":
    run_cli()
