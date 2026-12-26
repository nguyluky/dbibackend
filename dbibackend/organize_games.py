#!/usr/bin/env python3
"""Sắp xếp file game Switch vào thư mục theo Title ID gốc.

Mặc định chỉ xem trước; thêm --apply để di chuyển thật.
"""

import argparse
import json
import re
import shutil
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from nsz.Fs import File, Nca, Nsp, Xci, factory
from nsz.nut import Keys

SCRIPT_DIR = Path(__file__).resolve().parent
SOURCE_DIR = Path("/home/luky/Downloads/Games")
OUTPUT_DIR = SOURCE_DIR / "organized"
KEYS_PATH = SCRIPT_DIR / "../.venv/bin/prod.keys"
DB_PATH = SCRIPT_DIR / "US.en.json"
EXTENSIONS = {".nsp", ".xci", ".nsz"}

ContentType = Literal["Base", "Update", "DLC", "Unknown"]


@dataclass
class GameFile:
    path: Path
    title_ids: list[str]  # đã sắp xếp, chữ thường
    version: str | None


def get_base_title_id(title_id: str) -> str:
    # Base: +0x0000, Update: +0x0800, DLC: +0x1001..0x1FFF
    return f"{int(title_id, 16) & ~0x1FFF:016x}"


def get_content_type(title_id: str) -> ContentType:
    if not re.fullmatch(r"[0-9a-fA-F]{16}", title_id):
        return "Unknown"
    value = int(title_id, 16)
    if value & 0x1000:
        return "DLC"
    return {0x000: "Base", 0x800: "Update"}.get(value & 0xFFF, "Unknown")


def nca_title_id(entry) -> str | None:
    """Title ID trong header của một file .cnmt.nca."""
    if not isinstance(entry, Nca.Nca) or not str(entry._path).endswith(".cnmt.nca"):
        return None
    if entry.header is None or entry.header.titleId is None:
        return None
    return entry.header.titleId.lower()


def xml_values(xml: bytes, tag: str) -> list[str]:
    pattern = f"<{tag}>(.*?)</{tag}>".encode()
    return [value.decode().strip() for value in re.findall(pattern, xml)]


def read_game_file(path: Path) -> GameFile:
    """Mở file một lần, lấy cả Title ID lẫn version."""
    title_ids: set[str] = set()
    versions: set[str] = set()
    container = None

    try:
        container = factory(path)
        container.open(str(path))

        if isinstance(container, Nsp.Nsp):
            for entry in container:
                if title_id := nca_title_id(entry):
                    title_ids.add(title_id)
                elif isinstance(entry, File.File) and str(entry._path).endswith(".cnmt.xml"):
                    xml = entry.read()
                    # Chỉ lấy <Id> đầu tiên (ID của title, không phải của từng NCA)
                    for raw in xml_values(xml, "Id")[:1]:
                        title_ids.add(raw.lower().removeprefix("0x"))
                    versions.update(xml_values(xml, "Version")[:1])

        elif isinstance(container, Xci.Xci):
            for partition in container.hfs0 or []:
                for entry in partition:
                    title_id = nca_title_id(entry)
                    if title_id and entry.header.isGameCard:
                        title_ids.add(title_id)

    except Exception as e:
        print(f"[ERROR] {path}: {e}")

    finally:
        if container:
            try:
                container.close()
            except Exception:
                pass

    # Không có XML thì lấy version từ tên file, ví dụ [v196608]
    if not versions and (match := re.search(r"\[v(\d+)\]", path.name)):
        versions.add(match.group(1))

    version = max(versions, key=lambda v: (len(v), v), default=None)
    return GameFile(path, sorted(title_ids), version)


def sanitize_name(name: str, max_length: int = 50) -> str:
    name = re.sub(r"[™®©]", "", name)
    name = unicodedata.normalize("NFKC", name).replace("–", "-").replace("—", "-")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)
    name = " ".join(name.split())

    if len(name) > max_length:
        cut = name[: max_length + 1]
        name = cut.rsplit(" ", 1)[0] if " " in cut else name[:max_length]

    return name.strip(" .-") or "Unknown Game"


INFO_FIELDS = (
    "nsuId", "publisher", "developer", "category", "intro", "description",
    "numberOfPlayers", "rating", "ratingContent", "iconUrl", "bannerUrl",
    "screenshots",
)


def load_game_db(db_path: Path) -> dict[str, dict]:
    """Đổi key từ nsuId sang Title ID (chữ thường)."""
    with db_path.open(encoding="utf-8") as f:
        database = json.load(f)

    games: dict[str, dict] = {}
    # Nếu trùng Title ID, ưu tiên bản không phải demo
    for entry in sorted(database.values(), key=lambda e: bool(e.get("isDemo"))):
        if entry.get("id"):
            games.setdefault(entry["id"].lower(), entry)
    return games


def game_info(entry: dict) -> dict:
    info = {key: entry[key] for key in INFO_FIELDS if entry.get(key) is not None}
    if languages := entry.get("languages"):
        info["languages"] = list(dict.fromkeys(languages))  # bỏ "zh" lặp
    if date := str(entry.get("releaseDate") or ""):
        if len(date) == 8:
            info["releaseDate"] = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    return info


def find_files() -> list[Path]:
    return sorted(
        p for p in SOURCE_DIR.rglob("*")
        if p.suffix.lower() in EXTENSIONS
        and p.is_file()
        and not p.is_relative_to(OUTPUT_DIR)  # bỏ qua file đã sắp xếp
    )


def group_by_game(paths: list[Path]) -> dict[str, list[GameFile]]:
    groups: dict[str, list[GameFile]] = {}
    for path in paths:
        game = read_game_file(path)
        base_ids = {get_base_title_id(t) for t in game.title_ids}

        if len(base_ids) != 1:
            reason = "Không đọc được Title ID" if not base_ids else "Chứa nhiều game"
            print(f"[SKIP] {reason}: {path} {game.title_ids}")
            continue

        groups.setdefault(base_ids.pop(), []).append(game)
    return groups


def target_folder(base_id: str, name: str) -> Path:
    # Dùng lại thư mục đã có của cùng Title ID, kể cả khi tên cũ khác
    prefix = f"[{base_id}]"
    if OUTPUT_DIR.is_dir():
        for folder in OUTPUT_DIR.iterdir():
            if folder.is_dir() and folder.name.lower().startswith(prefix):
                return folder
    return OUTPUT_DIR / f"{prefix} {sanitize_name(name)}"


def write_metadata(folder: Path, base_id: str, entry: dict, moved: list[GameFile]) -> None:
    path = folder / "metadata.json"
    files: dict[str, dict] = {}

    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            files = {item["name"]: item for item in old["files"]}
        except (ValueError, KeyError, TypeError):
            backup = path.with_suffix(".json.bak")
            path.replace(backup)
            print(f"[WARN] metadata.json lỗi, đã đổi tên thành {backup}")

    for game in moved:
        files[game.path.name] = {
            "name": game.path.name,
            "contents": [
                {"title_id": t, "type": get_content_type(t)} for t in game.title_ids
            ],
            "version": game.version,
        }

    data = {
        "title_id": base_id,
        "name": entry.get("name") or "Unknown Game",
        **game_info(entry),
        "files": list(files.values()),
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def organize(groups: dict[str, list[GameFile]], db: dict[str, dict], apply: bool) -> None:
    for base_id, games in sorted(groups.items()):
        entry = db.get(base_id, {})
        name = entry.get("name") or "Unknown Game"
        folder = target_folder(base_id, name)
        print(f"[ORGANIZE] {folder.name} -> {len(games)} file")

        moved = []
        for game in games:
            types = ", ".join(f"{t} {get_content_type(t)}" for t in game.title_ids)
            print(f"  - [{types}] : {game.path.name}")

            destination = folder / game.path.name
            if destination.exists() or destination in (folder / g.path.name for g in moved):
                print("    [SKIP] Đã có file trùng tên ở thư mục đích")
                continue

            if apply:
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    shutil.move(game.path, destination)
                except OSError as e:
                    print(f"    [ERROR] {e}")
                    continue
            moved.append(game)

        if apply and moved:
            write_metadata(folder, base_id, entry, moved)


def main() -> None:
    parser = argparse.ArgumentParser(description="Sắp xếp file game Switch")
    parser.add_argument("--apply", action="store_true", help="di chuyển file thật")
    args = parser.parse_args()

    Keys.load(str(KEYS_PATH))
    db = load_game_db(DB_PATH)

    files = find_files()
    print(f"Tìm thấy {len(files)} file")
    organize(group_by_game(files), db, args.apply)

    if not args.apply:
        print("\nĐây là bản xem trước. Chạy lại với --apply để di chuyển file.")


if __name__ == "__main__":
    main()