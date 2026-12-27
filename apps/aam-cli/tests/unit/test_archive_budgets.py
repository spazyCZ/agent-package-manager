"""Archive extraction enforces entry, size and depth budgets while writing."""

import io
import tarfile
from pathlib import Path

import pytest

from aam_cli.utils.archive import DEFAULT_LIMITS, ExtractLimits, extract_archive


def make(tmp_path: Path, entries: list[tuple[str, bytes | str | None]], name: str = "a.aam") -> Path:
    """entries: (name, data) for a file, (name, None) for a directory, (name, "link:target") for a symlink."""
    path = tmp_path / name
    with tarfile.open(path, "w:gz") as tar:
        for entry, data in entries:
            info = tarfile.TarInfo(entry)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif isinstance(data, str) and data.startswith("link:"):
                info.type = tarfile.SYMTYPE
                info.linkname = data[5:]
                tar.addfile(info)
            elif isinstance(data, str) and data.startswith("hard:"):
                info.type = tarfile.LNKTYPE
                info.linkname = data[5:]
                tar.addfile(info)
            elif isinstance(data, str) and data == "fifo":
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)
            else:
                raw = data.encode() if isinstance(data, str) else data
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
    return path


def test_defaults_are_documented_numbers() -> None:
    assert ExtractLimits(max_entries=10_000, max_total_bytes=200_000_000,
                                           max_file_bytes=50_000_000, max_depth=32) == DEFAULT_LIMITS


def test_valid_archive_extracts(tmp_path: Path) -> None:
    arc = make(tmp_path, [("aam.yaml", "x: 1\n"), ("skills/a/", None), ("skills/a/SKILL.md", "hello\n")])
    dest = tmp_path / "out"
    extract_archive(arc, dest)
    assert (dest / "skills/a/SKILL.md").read_text() == "hello\n"


@pytest.mark.parametrize("entries,limits,needle", [
    ([(f"f{i}", "x") for i in range(11)], ExtractLimits(max_entries=10), "entries"),
    ([("a", b"x" * 600), ("b", b"x" * 600)], ExtractLimits(max_total_bytes=1000), "total"),
    ([("a", b"x" * 600)], ExtractLimits(max_file_bytes=500), "file"),
    ([("a/b/c/d/e.txt", "x")], ExtractLimits(max_depth=3), "deep"),
    ([("a", "1"), ("a", "2")], None, "duplicate"),
    ([("a", "1"), ("./a", "2")], None, "duplicate"),
    ([("l", "link:/etc/passwd")], None, "type"),
    ([("h", "hard:other")], None, "type"),
    ([("p", "fifo")], None, "type"),
    ([("../x", "1")], None, "traversal"),
    ([("/abs", "1")], None, "bsolute"),
])
def test_budgets_and_policies_reject(tmp_path: Path, entries: list, limits: ExtractLimits | None, needle: str) -> None:
    arc = make(tmp_path, entries)
    dest = tmp_path / "out"
    with pytest.raises(ValueError, match=f"(?i){needle}"):
        extract_archive(arc, dest, limits) if limits else extract_archive(arc, dest)
    assert not dest.exists()


def test_failure_halfway_removes_what_was_written(tmp_path: Path) -> None:
    arc = make(tmp_path, [("ok.txt", "fine"), ("big", b"x" * 600)])
    dest = tmp_path / "out"
    with pytest.raises(ValueError):
        extract_archive(arc, dest, ExtractLimits(max_file_bytes=500))
    assert not dest.exists()


def test_existing_destination_is_kept_but_emptied_of_partial_output(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    arc = make(tmp_path, [("ok.txt", "fine"), ("big", b"x" * 600)])
    with pytest.raises(ValueError):
        extract_archive(arc, dest, ExtractLimits(max_file_bytes=500))
    assert list(dest.iterdir()) == []


def test_zip_bomb_like_archive_is_stopped_by_total(tmp_path: Path) -> None:
    arc = make(tmp_path, [(f"z{i}", b"\0" * 400_000) for i in range(10)])
    assert arc.stat().st_size < 50_000
    with pytest.raises(ValueError, match="(?i)total"):
        extract_archive(arc, tmp_path / "out", ExtractLimits(max_total_bytes=1_000_000))


def test_archives_made_with_tar_dot_have_a_root_entry_and_dot_slash_names(tmp_path: Path) -> None:
    """`tar -C dir -c .` writes './' and './name' entries; the registry's samples are built this way."""
    arc = make(tmp_path, [("./", None), ("./aam.yaml", "x: 1\n"), ("./skills/", None), ("./skills/a/", None),
                          ("./skills/a/SKILL.md", "hi\n")])
    dest = tmp_path / "out"
    extract_archive(arc, dest)
    assert (dest / "aam.yaml").read_text() == "x: 1\n"
    assert (dest / "skills/a/SKILL.md").read_text() == "hi\n"


def test_a_root_entry_twice_is_not_a_duplicate_problem_but_a_file_twice_is(tmp_path: Path) -> None:
    arc = make(tmp_path, [("./", None), ("./a", "1"), ("a", "2")])
    with pytest.raises(ValueError, match="(?i)duplicate"):
        extract_archive(arc, tmp_path / "out")


def test_install_reports_a_bad_archive_instead_of_falling_back_to_sources(tmp_path: Path) -> None:
    from aam_cli.registry.errors import RegistryError
    from aam_cli.utils.archive import extract_archive_checked

    arc = make(tmp_path, [("../x", "1")])
    with pytest.raises(RegistryError) as info:
        extract_archive_checked(arc, tmp_path / "out")
    assert info.value.code == "AAM_ARCHIVE_INVALID"


class TestTarMetadataIsBudgeted:
    """tarfile reads pax and GNU long-name records before it yields a member."""

    @staticmethod
    def pax_archive(tmp_path: Path, size: int, count: int = 1) -> Path:
        path = tmp_path / "meta.aam"
        with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            for i in range(count):
                info = tarfile.TarInfo(f"f{i}")
                info.size = 1
                info.pax_headers = {"comment": "x" * size}
                tar.addfile(info, io.BytesIO(b"x"))
        return path

    def test_huge_pax_metadata_is_refused_even_though_no_file_data_is_large(self, tmp_path: Path) -> None:
        arc = self.pax_archive(tmp_path, 3_000_000)
        assert arc.stat().st_size < 50_000
        with pytest.raises(ValueError, match="(?i)too large|expands"):
            extract_archive(arc, tmp_path / "out", ExtractLimits(max_total_bytes=100_000, max_entries=10))
        assert not (tmp_path / "out").exists()

    def test_many_small_metadata_records_are_refused(self, tmp_path: Path) -> None:
        arc = self.pax_archive(tmp_path, 20_000, count=20)
        with pytest.raises(ValueError, match="(?i)too large|expands"):
            extract_archive(arc, tmp_path / "out", ExtractLimits(max_total_bytes=100_000, max_entries=20))

    def test_a_huge_gnu_long_name_record_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "long.aam"
        with tarfile.open(path, "w:gz", format=tarfile.GNU_FORMAT) as tar:
            info = tarfile.TarInfo("x" * 3_000_000)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        with pytest.raises(ValueError, match="(?i)too large|expands"):
            extract_archive(path, tmp_path / "out", ExtractLimits(max_total_bytes=10_000, max_entries=10))

    def test_ordinary_archives_stay_within_the_input_budget(self, tmp_path: Path) -> None:
        arc = make(tmp_path, [(f"f{i}", "x") for i in range(50)])
        extract_archive(arc, tmp_path / "out", ExtractLimits(max_total_bytes=1000, max_entries=50))
        assert len(list((tmp_path / "out").iterdir())) == 50
