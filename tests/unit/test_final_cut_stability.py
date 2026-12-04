"""Automatic highlights retain the steady portion of a take after camera shake."""

from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from final_cut.plan import Shot

CLIP = "a" * 32


def test_read_export_keeps_steady_suffix_in_source_frames(tmp_path: Path) -> None:
    from final_cut.stability import stable_export_ranges

    source = Shot(clip=CLIP, first=120, end=240)
    export = tmp_path / "analysis.fcpxml"
    proxy = tmp_path / "input.mov"
    export.write_text(
        '<fcpxml><resources><asset id="a" start="0s"><media-rep kind="original-media" '
        f'src="{proxy.as_uri()}"/></asset></resources><library><event>'
        '<project name="Veetbot analysis abc"><sequence><spine>'
        '<asset-clip ref="a" duration="5s"><adjust-stabilization/>'
        '<analysis-marker start="0s" duration="3/2s"><stabilization-type '
        'value="excessiveShake"/></analysis-marker></asset-clip></spine></sequence>'
        "</project></event></library></fcpxml>"
    )
    assert stable_export_ranges(export, "Veetbot analysis abc", proxy, source, Fraction(24)) == [
        Shot(clip=CLIP, first=156, end=240)
    ]


@pytest.mark.parametrize(
    "invalid", ["", "shifted_video", "retimed", "other_picture", "disabled_video", "disabled_clip"]
)
def test_stabilized_av_export_maps_wrapped_video_to_its_source(
    tmp_path: Path, invalid: str
) -> None:
    import xml.etree.ElementTree as ET

    from final_cut.stability import stable_export_ranges

    proxy = tmp_path / "private proxy.mp4"
    root = ET.fromstring(
        '<fcpxml><resources><asset id="r3"><media-rep kind="original-media"/></asset></resources>'
        '<library><event><project name="private"><sequence><spine><clip offset="0s" duration="5s">'
        '<video ref="r3" offset="0s" duration="5s"><adjust-stabilization type="automatic"/>'
        '<audio ref="r3" lane="-1" offset="0s" duration="5s"/></video>'
        '<analysis-marker start="1s" duration="1s"><stabilization-type value="excessiveShake"/>'
        "</analysis-marker></clip></spine></sequence></project></event></library></fcpxml>"
    )
    rep = root.find(".//media-rep")
    video = root.find(".//video")
    assert rep is not None and video is not None
    rep.set("src", proxy.as_uri())
    if invalid.startswith("disabled_"):
        component = root.find(".//" + invalid.removeprefix("disabled_"))
        assert component is not None
        component.set("enabled", "0")
    elif invalid == "shifted_video":
        video.set("start", "1s")
    elif invalid == "retimed":
        ET.SubElement(video, "timeMap")
    elif invalid == "other_picture":
        ET.SubElement(video, "asset-clip", ref="another", lane="1")
    export = tmp_path / "native.fcpxml"
    ET.ElementTree(root).write(export)
    shot = Shot(clip=CLIP, first=120, end=240)
    if invalid:
        with pytest.raises(ValueError):
            stable_export_ranges(export, "private", proxy, shot, Fraction(24))
        return
    assert stable_export_ranges(export, "private", proxy, shot, Fraction(24)) == [
        Shot(clip=CLIP, first=120, end=144),
        Shot(clip=CLIP, first=168, end=240),
    ]


def test_bundled_fcptool_round_trip_preserves_native_shake_interval(tmp_path: Path) -> None:
    import shutil
    import subprocess
    import xml.etree.ElementTree as ET

    from final_cut.plan import Clip, timeline
    from final_cut.stability import FCPTOOL, stable_export_ranges

    if not FCPTOOL.is_file() or not shutil.which("ffmpeg"):
        pytest.skip("Requires Final Cut Pro and FFmpeg on the editing Mac")
    work = tmp_path.resolve()
    clip = Clip(
        id=CLIP,
        name="Veetbot sample.mp4",
        fingerprint="fixture",
        fps="24",
        origin=0,
        frames=96,
        height=360,
        width=640,
        channels=0,
    )
    proxy = work / clip.name
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=640x360:r=24:d=4",
            "-c:v",
            "libx264",
            str(proxy),
        ],
        check=True,
        timeout=30,
    )
    shot = Shot(clip=CLIP, first=0, end=96)
    library = work / "Roundtrip.fcpbundle"
    root = ET.fromstring(timeline("fixture", [shot], {CLIP: clip}, work, library))
    node = root.find("./project/sequence/spine/asset-clip")
    assert node is not None
    marker = ET.SubElement(node, "analysis-marker", start="1s", duration="1s")
    ET.SubElement(marker, "stabilization-type", value="excessiveShake")
    document = work / "input.fcpxml"
    ET.ElementTree(root).write(document, encoding="utf-8", xml_declaration=True)
    export = work / "output.fcpxmld"
    for args in (
        ["import", str(document), "--new", str(library)],
        ["export", str(library), "--output", str(export)],
    ):
        subprocess.run([str(FCPTOOL), "xml", *args], check=True, timeout=45)
    assert stable_export_ranges(
        export / "Info.fcpxml", "Veetbot cut fixture", proxy, shot, Fraction(24)
    ) == [Shot(clip=CLIP, first=0, end=24), Shot(clip=CLIP, first=48, end=96)]


def test_jolts_removed_steady_subject_and_smooth_pan_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import media, stability

    background = np.random.default_rng(355).integers(0, 256, (96, 160), dtype=np.uint8)
    frames = []
    for i in range(100):
        # A violently oscillating camera settles, then pans while a subject moves centrally.
        x = (7 if i % 2 else -7) if i < 30 else i - 30
        frame = np.roll(background, x, axis=1)
        frame[35:58, 68 + i % 12 : 80 + i % 12] = 255
        frames.append(frame)
    monkeypatch.setattr(media, "run", lambda _: np.stack(frames).tobytes())
    shot = Shot(clip=CLIP, first=200, end=300)
    spans = stability.picture_spans(tmp_path / "excerpt.mp4", shot, Fraction(20))
    ranges = [s for s in spans if s.state == "usable"]
    assert len(ranges) == 1
    assert 230 <= ranges[0].first <= 238
    assert ranges[0].end == 300


def test_incomplete_measurement_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from final_cut import media, stability

    monkeypatch.setattr(media, "run", lambda _: bytes(160 * 96 * 3))
    with pytest.raises(ValueError, match="Incomplete"):
        stability.picture_spans(
            tmp_path / "proxy.mp4", Shot(clip=CLIP, first=0, end=20), Fraction(20)
        )


def test_revision_only_reuses_frames_inside_its_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from final_cut import stability
    from final_cut.plan import Clip

    shot = Shot(clip=CLIP, first=100, end=200)
    clip = Clip(
        id=CLIP,
        name="take",
        fingerprint="generation",
        origin=0,
        fps="25",
        frames=300,
        width=640,
        height=360,
        channels=0,
    )
    scan = Mock(return_value=([shot], "local_motion"))
    monkeypatch.setattr(stability, "screen", scan)
    stability.check_revision(
        Mock(), "grant", [shot.model_copy(update={"end": 185})], [shot], {CLIP: clip}
    )
    scan.assert_not_called()
    with pytest.raises(ValueError, match="unstable"):
        stability.check_revision(
            Mock(), "grant", [shot.model_copy(update={"first": 80})], [shot], {CLIP: clip}
        )
    scan.assert_called_once()


def test_focus_checked_revision_rejects_soft_frames_added_at_a_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from final_cut import stability, video_tasks
    from final_cut.plan import Clip
    from task_library.video import Span

    shot = Shot(clip=CLIP, first=55, end=110)
    parent = [shot.model_copy(update={"end": 100})]
    clips: dict[str, Clip] = {CLIP: Mock(fps="24")}
    monkeypatch.setattr(stability, "screen", lambda e, g, s, n: ([s], "local_motion"))
    check = Mock(
        return_value=([Span(76, 100, "usable"), Span(100, 110, "excluded")], "subject_regions")
    )
    monkeypatch.setattr(video_tasks, "focus_ranges", check)
    stability.check_revision(Mock(), "grant", parent, parent, clips, focus=True)
    check.assert_not_called()
    with pytest.raises(ValueError, match="out-of-focus"):
        stability.check_revision(Mock(), "grant", [shot], parent, clips, focus=True)
    assert check.call_args.args[-1] == shot.model_copy(update={"first": 76})


@pytest.mark.parametrize("unavailable", ["import", "toolchain", "timeline", "export"])
def test_final_cut_unavailable_does_not_repeat_failed_ui_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: str
) -> None:
    from unittest.mock import Mock

    from final_cut import media, stability
    from final_cut.plan import Clip

    clip = Clip(
        id=CLIP,
        name="take",
        fingerprint="generation",
        origin=0,
        fps="25",
        frames=100,
        width=640,
        height=360,
        channels=0,
    )
    shot = Shot(clip=CLIP, first=20, end=80)
    editor = Mock(state=tmp_path)
    (tmp_path / "grant").mkdir()
    (tmp_path / "excerpt.mp4").touch()
    editor.excerpt_directory.return_value = tmp_path
    editor.clips.return_value = {CLIP: clip}
    native = tmp_path / "fcptool"
    native.touch()
    monkeypatch.setattr(stability, "FCPTOOL", native)
    from tempfile import TemporaryDirectory

    def guard(
        state: Path, proxy: Path, source: Clip, interval: Shot, session: stability.NativeSession
    ) -> list[Shot]:
        with TemporaryDirectory(dir=tmp_path) as private:
            return stability.final_cut_ranges(Path(private), proxy, source, interval, session)

    monkeypatch.setattr(stability, "guarded_ranges", guard)
    swift = Mock(
        return_value=Mock(stdout=b"timeline" if unavailable == "timeline" else b"complete")
    )
    monkeypatch.setattr("final_cut.stability.subprocess.run", swift)
    replies: list[bytes | ValueError] = [b"", b"", b""]
    failed_call = {"import": 0, "toolchain": 1, "export": 2}.get(unavailable)
    if failed_call is not None:
        replies[failed_call] = ValueError("Native operation failed")
    run = Mock(side_effect=replies)
    monkeypatch.setattr(media, "run", run)
    from task_library.video import Span

    monkeypatch.setattr(
        stability, "picture_spans", lambda *args: [Span(shot.first, shot.end, "usable")]
    )
    session = stability.NativeSession()
    expected = {
        "import": "local_motion_import_unavailable",
        "toolchain": "local_motion_control_unavailable",
        "timeline": "local_motion_timeline_unconfirmed",
        "export": "local_motion_export_unavailable",
    }[unavailable]
    for _ in range(2):
        assert stability.screen(editor, "grant", shot, session) == ([shot], expected)
    assert run.call_count == {"import": 1, "toolchain": 2, "timeline": 2, "export": 3}[unavailable]
    assert swift.call_count == int(unavailable in {"timeline", "export"})


@pytest.mark.parametrize(
    ("outcome", "tagged"),
    [
        (b"complete", True),
        (b"analysis", True),
        (b"analysis", False),
        (b"recovered:complete", True),
        (b"recovered:complete", False),
        (b"cleanup", True),
    ],
)
def test_analysis_requests_native_stabilization_and_reads_private_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: bytes, tagged: bool
) -> None:
    import xml.etree.ElementTree as ET

    from final_cut import media, stability
    from final_cut.plan import Clip

    proxy = tmp_path / "excerpt.mp4"
    proxy.touch()
    source = Shot(clip=CLIP, first=120, end=240, gain_db=-3)
    clip = Clip(
        id=CLIP,
        name="take.mov",
        fingerprint="generation",
        origin=5400,
        fps="24",
        frames=300,
        width=1280,
        height=720,
        channels=0,
    )
    calls = []

    def run(argv: list[str], *, timeout: int) -> bytes:
        calls.append(Path(argv[0]).name)
        if calls[-1] == "swift":
            project, library = argv[-2:]
            root = ET.parse(tmp_path / "analysis.fcpxml")
            assert Path(library).is_dir()
            node = root.find("./event/project/sequence/spine/asset-clip")
            assert node is not None and node.get("name") == project.replace(
                "Veetbot cut", "Veetbot sample"
            )
            assert node.find("adjust-stabilization[@enabled='1']") is not None
            local_proxy = tmp_path / (project.replace("Veetbot cut", "Veetbot sample") + ".mp4")
            assert local_proxy.samefile(proxy)
            assert (
                root.find(f"./resources/asset/media-rep[@src='{local_proxy.as_uri()}']") is not None
            )
            assert Path(library).parent == tmp_path
            return outcome
        elif argv[1:3] == ["xml", "import"]:
            assert argv[-2] == "--new"
            Path(argv[-1]).mkdir()
        elif calls[-1] == "fcptool":
            assert argv[1:3] == ["xml", "export"]
            root = ET.parse(tmp_path / "analysis.fcpxml")
            node = root.find("./event/project/sequence/spine/asset-clip")
            assert node is not None
            if tagged:
                marker = ET.SubElement(node, "analysis-marker", start="1/48s", duration="47/48s")
                ET.SubElement(marker, "stabilization-type", value="excessiveShake")
            out = Path(argv[-1])
            out.mkdir()
            root.write(out / "Info.fcpxml")
        return b""

    from subprocess import CompletedProcess

    monkeypatch.setattr(
        "final_cut.stability.subprocess.run",
        lambda argv, **kw: CompletedProcess(argv, 0, stdout=run(argv, timeout=0)),
    )
    monkeypatch.setattr(media, "run", run)
    session = stability.NativeSession()
    if outcome == b"cleanup":
        with pytest.raises(ValueError):
            stability.final_cut_ranges(tmp_path, proxy, clip, source, session)
        assert session.unavailable == "local_motion_" + outcome.decode() + "_unconfirmed"
        assert calls.count("fcptool") == (1 if outcome == b"cleanup" else 2)
        return
    result = stability.final_cut_ranges(tmp_path, proxy, clip, source, session)
    assert [(s.first, s.end) for s in result] == [(144 if tagged else 120, 240)]
    assert session.partial is (outcome != b"complete")
    assert session.unavailable is None
    assert calls == ["fcptool", "xcode-select", "swift", "fcptool"]


def test_adjacent_parent_ranges_do_not_require_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from final_cut import stability

    shot = Shot(clip=CLIP, first=0, end=240)
    monkeypatch.setattr(stability, "screen", lambda *args: pytest.fail("Already screened"))
    stability.check_revision(
        Mock(),
        "grant",
        [shot],
        [shot.model_copy(update={"end": 120}), shot.model_copy(update={"first": 120})],
        {CLIP: Mock(fps="24")},
    )


def test_detached_analysis_occupies_one_native_slot_across_jobs(tmp_path: Path) -> None:
    import fcntl
    from unittest.mock import Mock

    from final_cut import stability

    session = stability.NativeSession()
    with (tmp_path / "native-stability.lock").open("a+b") as prior:
        fcntl.flock(prior, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="still closing"):
            stability.guarded_ranges(tmp_path, tmp_path / "sample", Mock(), Mock(), session)
    assert session.unavailable == "local_motion_control_busy"


def test_mac_recovery_discards_a_reused_pid_without_signaling_it(tmp_path: Path) -> None:
    import json
    import os
    import subprocess
    import sys

    from final_cut import stability

    if sys.platform != "darwin":
        pytest.skip("Final Cut process ownership uses macOS birth timestamps")
    record = tmp_path / "owner.json"
    record.write_text(json.dumps({"pid": os.getpid(), "seconds": 0, "micros": 0}))
    reply = subprocess.run(
        [
            "/usr/bin/swift",
            str(Path(stability.__file__).with_name("analyze_shake.swift")),
            "--recover",
            str(record),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert reply.stdout.strip() == "closed"
    assert not record.exists()


def test_downgrade_cleanup_requires_confirmed_native_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from final_cut import media, stability

    scratch = tmp_path / "native-stability-work"
    scratch.mkdir()
    owner = scratch / "owner.json"
    owner.touch()
    monkeypatch.setattr(media, "run", lambda *args, **kwargs: b"cleanup")
    with pytest.raises(ValueError, match="still closing"):
        stability.cleanup_analysis(tmp_path)
    assert owner.exists()

    def recovered(argv: list[str], *, timeout: int) -> bytes:
        if argv[0] == "/usr/bin/swift":
            owner.unlink()
        return b"closed"

    monkeypatch.setattr(media, "run", recovered)
    stability.cleanup_analysis(tmp_path)
    assert not scratch.exists()


@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("tagged", [True, False])
def test_native_provenance_and_uncertain_motion_reach_the_range_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tagged: bool, partial: bool
) -> None:
    from unittest.mock import Mock

    from final_cut import stability
    from task_library.video import Span

    shot = Shot(clip=CLIP, first=50, end=100, gain_db=-6)
    editor = Mock()
    editor.excerpt_directory.return_value = tmp_path
    (tmp_path / "excerpt.mp4").touch()
    monkeypatch.setattr(stability, "FCPTOOL", tmp_path / "excerpt.mp4")
    monkeypatch.setattr(stability, "picture_spans", lambda *args: [Span(50, 100, "uncertain")])
    interval = Shot(clip=CLIP, first=60 if tagged else 50, end=100)
    monkeypatch.setattr(stability, "guarded_ranges", lambda *args: [interval])
    spans, method = stability.screen_spans(
        editor, "grant", shot, Mock(fps="24"), stability.NativeSession(partial=partial)
    )
    assert spans == ([Span(50, 60, "excluded")] if tagged else []) + [
        Span(interval.first, 100, "uncertain")
    ]
    assert (
        method
        == {
            (False, False): "final_cut_no_tags_and_local_motion",
            (False, True): "local_motion_analysis_unconfirmed",
            (True, False): "final_cut_tags_and_local_motion",
            (True, True): "final_cut_partial_tags_and_local_motion",
        }[tagged, partial]
    )
