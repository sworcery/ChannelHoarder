import errno
import os

from app.services.download_service import move_finished_files

BASE = "Show - 2026-01-01 - Same Title"


def _stage(tmp_path, tag: bytes, name: str = "tmp"):
    tmp = tmp_path / name
    tmp.mkdir()
    for ext in (".mp4", ".nfo", ".jpg", ".info.json", ".en.srt"):
        (tmp / (BASE + ext)).write_bytes(tag + ext.encode())
    return tmp


def _final(tmp_path):
    final = tmp_path / "final"
    final.mkdir(exist_ok=True)
    return final


def test_second_video_gets_suffix_and_first_untouched(tmp_path):
    final = _final(tmp_path)
    t1 = _stage(tmp_path, b"A", "t1")
    first = move_finished_files(str(t1), str(final), BASE, None)
    assert first == BASE
    t2 = _stage(tmp_path, b"B", "t2")
    second = move_finished_files(str(t2), str(final), BASE, str(final / (BASE + ".mp4")) + "x")
    assert second == BASE + " (2)"
    for ext in (".mp4", ".nfo", ".jpg", ".info.json", ".en.srt"):
        assert (final / (BASE + ext)).read_bytes() == b"A" + ext.encode()
        assert (final / (BASE + " (2)" + ext)).read_bytes() == b"B" + ext.encode()
    t3 = _stage(tmp_path, b"C", "t3")
    assert move_finished_files(str(t3), str(final), BASE, None) == BASE + " (3)"


def test_redownload_replaces_own_file(tmp_path):
    final = _final(tmp_path)
    move_finished_files(str(_stage(tmp_path, b"A", "t1")), str(final), BASE, None)
    own = str(final / (BASE + ".mp4"))
    got = move_finished_files(str(_stage(tmp_path, b"N", "t2")), str(final), BASE, own)
    assert got == BASE
    assert (final / (BASE + ".mp4")).read_bytes() == b"N.mp4"
    assert not (final / (BASE + " (2).mp4")).exists()


def test_unknown_existing_file_is_kept(tmp_path):
    final = _final(tmp_path)
    (final / (BASE + ".mp4")).write_bytes(b"precious")
    got = move_finished_files(str(_stage(tmp_path, b"N", "t2")), str(final), BASE, None)
    assert got == BASE + " (2)"
    assert (final / (BASE + ".mp4")).read_bytes() == b"precious"
    assert (final / (BASE + " (2).mp4")).read_bytes() == b"N.mp4"


def test_cross_device_collision(tmp_path, monkeypatch):
    final = _final(tmp_path)
    (final / (BASE + ".mp4")).write_bytes(b"precious")
    t = _stage(tmp_path, b"N", "t2")
    real = os.replace

    def fake(a, b, *args, **kw):
        if str(a).startswith(str(t)):
            raise OSError(errno.EXDEV, "cross-device")
        return real(a, b, *args, **kw)

    monkeypatch.setattr(os, "replace", fake)
    got = move_finished_files(str(t), str(final), BASE, None)
    assert got == BASE + " (2)"
    assert (final / (BASE + ".mp4")).read_bytes() == b"precious"
    assert (final / (BASE + " (2).mp4")).read_bytes() == b"N.mp4"
    assert (final / (BASE + " (2).nfo")).exists()
    assert not list(final.glob("*.chmove"))
    assert not list(t.iterdir())


def test_unique_default_template_unchanged(tmp_path):
    final = _final(tmp_path)
    base = "Show - S01E01 - Title [abc123]"
    t = tmp_path / "t"
    t.mkdir()
    (t / (base + ".mp4")).write_bytes(b"x")
    (t / (base + ".nfo")).write_bytes(b"n")
    assert move_finished_files(str(t), str(final), base, None) == base
    assert sorted(os.listdir(final)) == [base + ".mp4", base + ".nfo"]


def test_redownload_of_suffixed_file_keeps_its_name(tmp_path):
    final = _final(tmp_path)
    (final / (BASE + ".mp4")).write_bytes(b"other")
    (final / (BASE + " (2).mp4")).write_bytes(b"mine")
    own = str(final / (BASE + " (2).mp4"))
    got = move_finished_files(str(_stage(tmp_path, b"N", "t")), str(final), BASE, own)
    assert got == BASE + " (2)"
    assert (final / (BASE + " (2).mp4")).read_bytes() == b"N.mp4"
    assert (final / (BASE + ".mp4")).read_bytes() == b"other"
    assert not (final / (BASE + " (3).mp4")).exists()


def _untracked(final, info: str | None):
    (final / (BASE + ".mp4")).write_bytes(b"old")
    if info is not None:
        (final / (BASE + ".info.json")).write_text(info)


def test_untracked_copy_with_matching_id_is_replaced(tmp_path):
    final = _final(tmp_path)
    _untracked(final, '{"id": "vid1"}')
    got = move_finished_files(str(_stage(tmp_path, b"N", "t")), str(final), BASE, None, "vid1", set())
    assert got == BASE
    assert (final / (BASE + ".mp4")).read_bytes() == b"N.mp4"


def test_untracked_copy_other_id_missing_or_bad_json_is_kept(tmp_path):
    for i, info in enumerate(['{"id": "other"}', None, "not json"]):
        final = tmp_path / f"f{i}"
        final.mkdir()
        _untracked(final, info)
        got = move_finished_files(str(_stage(tmp_path, b"N", f"t{i}")), str(final), BASE, None, "vid1", set())
        assert got == BASE + " (2)"
        assert (final / (BASE + ".mp4")).read_bytes() == b"old"


def test_tracked_file_with_matching_id_is_kept(tmp_path):
    final = _final(tmp_path)
    _untracked(final, '{"id": "vid1"}')
    tracked = {os.path.abspath(str(final / (BASE + ".mp4")))}
    got = move_finished_files(str(_stage(tmp_path, b"N", "t")), str(final), BASE, None, "vid1", tracked)
    assert got == BASE + " (2)"


def test_other_extension_at_stem_counts_as_taken(tmp_path):
    final = _final(tmp_path)
    (final / (BASE + ".mkv")).write_bytes(b"mkv")
    got = move_finished_files(str(_stage(tmp_path, b"N", "t")), str(final), BASE, None)
    assert got == BASE + " (2)"
    assert (final / (BASE + ".mkv")).read_bytes() == b"mkv"
