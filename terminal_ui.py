from __future__ import annotations

from collections import deque
import json
from pathlib import Path
import shutil
import textwrap

import engine


CHAT_ADVENTURE_PATH = Path(__file__).resolve().parent
HELP_TEXT = "Type a choice number or command text. Use restart for a new run or quit to leave."
EMPTY_INPUT_TEXT = "Enter one of the listed choices."
FINISHED_RUN_TEXT = "This run is over. Type restart to begin another run or quit to leave."


def terminal_width() -> int:
    width = shutil.get_terminal_size((100, 40)).columns
    return max(60, min(100, width))


def wrap_text_block(text: str, width: int, indent: str = "") -> list[str]:
    clean_text = str(text).strip()
    if not clean_text:
        return [f"{indent}-"]

    wrapped_lines: list[str] = []
    for paragraph in clean_text.splitlines():
        paragraph = paragraph.strip()
        if not paragraph:
            wrapped_lines.append("")
            continue
        wrapped_lines.extend(
            textwrap.wrap(
                paragraph,
                width=max(20, width - len(indent)),
                initial_indent=indent,
                subsequent_indent=indent,
            )
        )
    return wrapped_lines or [f"{indent}-"]


def format_flags(run: engine.AdventureRun) -> str:
    if not run.flags:
        return "none"
    return ", ".join(sorted(run.flags))


def format_progress(run: engine.AdventureRun) -> str:
    total_steps = len(run.template.scene_groups)
    current_step = min(run.progress_index + 1, total_steps)
    return f"Scene {current_step} of {total_steps}"


def parse_player_input(raw_input: str, available_commands: list[str]) -> tuple[str, str]:
    normalized = engine.normalize_command(raw_input)
    if not normalized:
        return ("empty", EMPTY_INPUT_TEXT)
    if normalized in {"quit", "exit"}:
        return ("quit", normalized)
    if normalized in {"restart", "new", "again"}:
        return ("restart", normalized)
    if normalized in {"help", "h"}:
        return ("help", normalized)
    if normalized.isdigit():
        choice_index = int(normalized) - 1
        if 0 <= choice_index < len(available_commands):
            return ("choice", available_commands[choice_index])
        return ("invalid", engine.INVALID_ACTION_TEXT)
    return ("choice", raw_input.strip())


def build_screen_text(run: engine.AdventureRun, history: deque[str]) -> str:
    width = terminal_width()
    divider = "=" * width
    current_scene_text = run.current_scene.intro_text if run.current_scene is not None else ""
    choices = run.available_commands()

    lines = [
        divider,
        run.template.name,
        format_progress(run),
        divider,
        "",
        "Scene",
    ]
    lines.extend(wrap_text_block(current_scene_text, width, indent="  "))

    lines.extend(["", "Recent"])
    if history:
        for item in history:
            lines.extend(wrap_text_block(item, width, indent="  "))
    else:
        lines.append("  No actions yet.")

    lines.extend(["", "Choices"])
    available_actions = run.available_actions()
    if len(available_actions) == 1 and available_actions[0].ends_scene and run.completed_actions:
        lines.append("  You have done everything useful here.")
    if choices:
        for index, command in enumerate(choices, start=1):
            lines.extend(wrap_text_block(f"{index}. {command}", width, indent="  "))
    else:
        lines.append("  No choices available.")

    lines.extend(
        [
            "",
            "State",
            f"  Flags: {format_flags(run)}",
        ]
    )

    if run.finished and run.ending_id:
        lines.append(f"  Ending: {run.ending_id}")

    lines.extend(["", "Input"])
    lines.extend(wrap_text_block(HELP_TEXT, width, indent="  "))
    if run.finished:
        lines.extend(wrap_text_block(FINISHED_RUN_TEXT, width, indent="  "))

    return "\n".join(lines)


def draw_screen(run: engine.AdventureRun, history: deque[str]) -> None:
    print("\033[2J\033[H", end="")
    print(build_screen_text(run, history))
    print()


def build_terminal_engine() -> engine.AdventureEngine:
    template_data = json.loads((CHAT_ADVENTURE_PATH / "adventures.json").read_text())
    if isinstance(template_data, list):
        template_data = template_data[0]
    return engine.AdventureEngine(engine.AdventureTemplate.from_dict(template_data))


def run_terminal_ui() -> None:
    game = build_terminal_engine()
    run = game.new_run()
    history: deque[str] = deque(maxlen=8)
    history.append("New run started.")

    while True:
        draw_screen(run, history)
        raw_input = engine.read_line("Command> ")
        if raw_input is None:
            print("Goodbye.")
            return

        action_type, action_value = parse_player_input(raw_input, run.available_commands())

        if action_type == "empty":
            history.append(action_value)
            continue
        if action_type == "help":
            history.append(HELP_TEXT)
            continue
        if action_type == "quit":
            print("Goodbye.")
            return
        if action_type == "restart":
            run = game.new_run()
            history.clear()
            history.append("New run started.")
            continue
        if run.finished:
            history.append(FINISHED_RUN_TEXT)
            continue
        if action_type == "invalid":
            history.append(action_value)
            continue

        chosen_command = action_value
        history.append(f"> {chosen_command}")

        try:
            result = run.choose(chosen_command)
        except ValueError as exc:
            history.append(str(exc))
            continue

        history.append(result.text)
        if result.game_finished:
            history.append("Run finished.")


if __name__ == "__main__":
    run_terminal_ui()
