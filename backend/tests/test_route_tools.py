"""Hold suggestions, photo import, scale, and planning from entered measurements. All images here are synthetic."""
from __future__ import annotations

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.analysis import beta, hold_suggest as hs
from app.main import create_app
from app.settings import Settings, load_pipeline_config
from app.worker import Worker

BLUE, RED, WALL = (200, 120, 30), (40, 40, 210), (225, 228, 230)       # BGR
SPOTS = [(100, 500), (140, 380), (90, 260), (150, 140)]


def wall(width=240, height=600, spots=SPOTS, color=BLUE):
    image = np.full((height, width, 3), WALL, np.uint8)
    for x, y in spots:
        cv2.circle(image, (x, y), 9, color, -1)
    cv2.circle(image, (200, 300), 9, RED, -1)
    return image


def tap(image, spot):
    return spot[0] / image.shape[1], spot[1] / image.shape[0]


def test_same_color_holds_are_suggested_and_other_colors_are_not():
    image = wall()
    found = hs.suggest(image, *tap(image, SPOTS[0]))["suggestions"]
    assert len(found) == 4
    centers = sorted((round(s["x"] * 240), round(s["y"] * 600)) for s in found)
    assert centers == sorted(SPOTS)                     # x and y are scaled separately, so the tall image keeps its shape
    assert all(s["radius"] == pytest.approx(9 / 240, abs=0.02) for s in found)


def test_existing_marks_are_not_suggested_again():
    image = wall()
    marked = [{"x": SPOTS[1][0] / 240, "y": SPOTS[1][1] / 600, "radius": 0.05}]
    assert len(hs.suggest(image, *tap(image, SPOTS[0]), existing=marked)["suggestions"]) == 3


def test_tapping_the_wall_is_refused_instead_of_marking_everything():
    image = wall()
    with pytest.raises(hs.SuggestionError, match="looks like wall"):
        hs.suggest(image, 0.5, 0.05)


def test_specks_are_ignored_and_tolerance_widens_the_match():
    image = wall()
    cv2.circle(image, (60, 60), 1, BLUE, -1)                                   # a speck
    cv2.circle(image, (200, 500), 9, (188, 124, 44), -1)                        # a slightly duller blue
    strict = hs.suggest(image, *tap(image, SPOTS[0]), tolerance="strict")["suggestions"]
    loose = hs.suggest(image, *tap(image, SPOTS[0]), tolerance="loose")["suggestions"]
    assert len(strict) == 4 and len(loose) == 5


def test_a_close_color_is_not_swept_in():
    """Orange holds on a wall with red ones: tapping orange must not outline the red."""
    orange, red = (40, 120, 235), (45, 60, 215)
    image = wall(color=orange)
    cv2.circle(image, (200, 300), 9, red, -1)
    cv2.circle(image, (60, 120), 9, red, -1)
    found = hs.suggest(image, *tap(image, SPOTS[0]))["suggestions"]
    assert sorted((round(s["x"] * 240), round(s["y"] * 600)) for s in found) == sorted(SPOTS)


def test_nothing_is_suggested_inside_another_suggestion():
    image = wall()
    cv2.circle(image, (100, 500), 26, BLUE, -1)                      # a large hold ...
    cv2.circle(image, (100, 500), 12, WALL, -1)                      # ... with a pale ring ...
    cv2.circle(image, (100, 500), 6, BLUE, -1)                       # ... and a same-colored bolt cover in its middle
    found = hs.suggest(image, 100 / 240, (500 - 19) / 600)["suggestions"]
    near = [s for s in found if abs(s["x"] * 240 - 100) < 30 and abs(s["y"] * 600 - 500) < 30]
    assert len(near) == 1 and near[0]["radius"] * 240 > 20


def test_streaks_edge_regions_and_far_larger_regions_are_not_suggested():
    image = wall()
    cv2.rectangle(image, (0, 560), (60, 600), BLUE, -1)             # a mat running off the picture
    cv2.line(image, (20, 30), (220, 60), BLUE, 3)                   # tape
    cv2.circle(image, (180, 200), 40, BLUE, -1)                     # far larger than the tapped hold
    found = hs.suggest(image, *tap(image, SPOTS[0]))["suggestions"]
    assert sorted((round(s["x"] * 240), round(s["y"] * 600)) for s in found) == sorted(SPOTS)


def shaded_hold(image, center, radius, color, shade=0.45):
    """A hold lit from above: the lower half is the same paint in shadow (every channel scaled down)."""
    cv2.circle(image, center, radius, color, -1)
    lower = np.zeros(image.shape[:2], np.uint8)
    cv2.circle(lower, center, radius, 1, -1)
    lower[: center[1] + 2] = 0
    image[lower == 1] = (np.array(color) * shade).astype(np.uint8)


def test_tapping_the_shaded_side_of_a_hold_finds_the_whole_hold():
    image = np.full((600, 400, 3), WALL, np.uint8)
    shaded_hold(image, (200, 300), 24, RED)
    fit = hs.fit_region(image, 200 / 400, 315 / 600)                      # tap in the shadow
    assert fit["radius"] * 400 == pytest.approx(24, abs=3)
    assert (fit["x"] * 400, fit["y"] * 600) == (pytest.approx(200, abs=3), pytest.approx(300, abs=3))


def test_shaded_and_lit_holds_of_one_color_are_suggested_together():
    image = np.full((600, 400, 3), WALL, np.uint8)
    shaded_hold(image, (100, 450), 20, RED)
    for center in ((300, 450), (120, 150)):
        cv2.circle(image, center, 20, RED, -1)
    found = hs.suggest(image, 100 / 400, 462 / 600)["suggestions"]       # tapped in the shadow
    assert sorted((round(s["x"] * 400 / 10), round(s["y"] * 600 / 10)) for s in found) == [(10, 45), (12, 15), (30, 45)]


def test_tapping_a_chalk_spot_finds_the_hold_under_it():
    image = np.full((600, 400, 3), (190, 200, 205), np.uint8)
    cv2.circle(image, (200, 300), 26, RED, -1)
    cv2.circle(image, (205, 295), 9, (238, 238, 240), -1)                 # chalk on the hold
    fit = hs.fit_region(image, 205 / 400, 295 / 600)
    assert fit["radius"] * 400 == pytest.approx(26, abs=3)


def test_a_black_hold_on_a_colored_panel_is_not_taken_for_the_panel():
    image = np.full((600, 400, 3), WALL, np.uint8)
    cv2.rectangle(image, (100, 200), (300, 400), RED, -1)                 # a red panel, smaller than the wall limit
    cv2.circle(image, (200, 300), 14, (25, 25, 25), -1)
    fit = hs.fit_region(image, 0.5, 0.5)
    assert fit["radius"] * 400 == pytest.approx(14, abs=3)


def test_same_colored_holds_that_touch_are_outlined_separately():
    image = np.full((600, 400, 3), WALL, np.uint8)
    cv2.circle(image, (170, 300), 26, BLUE, -1)
    cv2.circle(image, (226, 300), 26, BLUE, -1)                           # overlapping by 6 pixels: a narrow neck
    fit = hs.fit_region(image, 170 / 400, 0.5)
    assert fit["radius"] * 400 < 34 and fit["x"] * 400 < 185


def test_result_says_it_is_not_confirmation():
    image = wall()
    assert "not confirmed holds" in hs.suggest(image, *tap(image, SPOTS[0]))["note"]


def textured(seed=2):
    rng = np.random.default_rng(seed)
    image = np.full((568, 320, 3), 200, np.uint8)
    for _ in range(700):
        cv2.circle(image, (int(rng.integers(0, 320)), int(rng.integers(0, 568))), int(rng.integers(2, 5)), tuple(int(v) for v in rng.integers(0, 255, 3)), -1)
    return image


def test_clean_wall_removes_a_moving_climber():
    base = textured()
    frames = []
    for i in range(9):
        frame = base.copy()
        cv2.rectangle(frame, (20 + i * 30, 200), (60 + i * 30, 320), (0, 255, 0), -1)
        frames.append(frame)
    image, info = hs.clean_wall(frames[0], frames)
    assert info["basis"] == "clean_wall_median" and info["frames_used"] >= 5
    assert np.abs(image[260, 40].astype(int) - base[260, 40].astype(int)).max() < 12        # where the climber stood in the reference


def test_clean_wall_falls_back_when_frames_show_a_different_view():
    base = textured()
    other = [textured(seed=50 + i) for i in range(9)]                       # nothing in common with the reference
    image, info = hs.clean_wall(base, other)
    assert info["basis"] == "reference_frame" and np.array_equal(image, base)


def test_small_camera_shift_is_lined_up_before_combining():
    base = textured()
    reference = base.copy()
    cv2.rectangle(reference, (140, 240), (180, 330), (0, 255, 0), -1)        # the climber hides this part of the reference
    frames = []
    for i in range(9):
        moved = cv2.warpAffine(base, np.float32([[1, 0, 12 + i], [0, 1, -8]]), (320, 568), borderMode=cv2.BORDER_CONSTANT)
        cv2.rectangle(moved, (20 + i * 5, 400), (50 + i * 5, 470), (0, 255, 0), -1)
        frames.append(moved)
    image, info = hs.clean_wall(reference, frames)
    assert info["frames_realigned"] >= 5 and "shifted to line up" in info["detail"]
    for y, x in ((285, 160), (100, 60), (500, 250)):                         # behind the reference climber and elsewhere
        assert np.abs(image[y, x].astype(int) - base[y, x].astype(int)).max() < 30, (y, x)


def test_rotation_and_zoom_between_frames_are_corrected():
    base = textured()
    frames = [cv2.warpAffine(base, cv2.getRotationMatrix2D((160, 284), 0.6 + 0.1 * i, 1.01), (320, 568), borderMode=cv2.BORDER_CONSTANT) for i in range(8)]
    image, info = hs.clean_wall(base, frames)
    assert info["frames_realigned"] >= 5
    assert np.abs(image[200:400:40, 100:250:30].astype(int) - base[200:400:40, 100:250:30].astype(int)).mean() < 14


# ---- measurements and scale

def test_reach_lengths_scale_with_height_and_wingspan():
    short, tall = beta.body_from_measurements(160, 160), beta.body_from_measurements(190, 190)
    assert short.torso_cm == pytest.approx(46.1, abs=0.1) and short.leg_cm == pytest.approx(78.6, abs=0.1) and short.arm_cm == pytest.approx(54.2, abs=0.1)
    assert tall.body.leg_L == pytest.approx(short.body.leg_L)            # same proportions in torso units
    long_arms = beta.body_from_measurements(170, 185)
    assert long_arms.body.arm_L > beta.body_from_measurements(170, 170).body.arm_L


def test_scale_uses_pixel_distance_so_aspect_ratio_is_kept():
    horizontal = beta.torso_px({"x1": 0.25, "y1": 0.5, "x2": 0.75, "y2": 0.5, "cm": 100}, 720, 1280, 50)
    vertical = beta.torso_px({"x1": 0.5, "y1": 0.25, "x2": 0.5, "y2": 0.75, "cm": 100}, 720, 1280, 50)
    assert horizontal == pytest.approx(180) and vertical == pytest.approx(320)


def test_a_longer_reach_can_make_a_route_plannable():
    holds = [{"id": str(i), "x": x, "y": y, "radius": 0.03, "role": role, "use": use} for i, (x, y, role, use) in enumerate([
        (0.45, 0.70, "start", "hand"), (0.55, 0.70, "start", "hand"), (0.5, 0.86, "", "foot"), (0.5, 0.78, "", "foot"), (0.5, 0.55, "", "hand"),
        (0.5, 0.40, "finish", "hand")])]
    scale = {"x1": 0.5, "y1": 0.2, "x2": 0.5, "y2": 0.8, "cm": 300}        # the 1000 px picture shows 5 m of wall
    results = {}
    for name, (height, span) in {"short": (150, 140), "tall": (195, 205)}.items():
        measured = beta.body_from_measurements(height, span)
        output = beta.candidate_sequences(holds, 600, 1000, beta.torso_px(scale, 600, 1000, measured.torso_cm), measured.body)
        results[name] = (output["status"], output["rules"]["level"] > 0)
    assert results == {"short": ("ready", True), "tall": ("ready", False)}     # the short climber only with loosened rules


# ---- photo import through the real API and worker

@pytest.fixture()
def env(tmp_path):
    settings = Settings(tmp_path / "appdata")
    return settings, TestClient(create_app(settings)), Worker(settings, load_pipeline_config())


def photo_attempt(env, tmp_path, name="wall.png"):
    _, client, worker = env
    path = tmp_path / name
    cv2.imwrite(str(path), wall(width=241, height=601))                    # odd size on purpose
    with path.open("rb") as handle:
        created = client.post("/api/attempts", files={"file": (name, handle, "image/png")}, data={"title": "Synthetic wall"})
    assert created.status_code == 201 and created.json()["kind"] == "photo"
    assert worker.process_one()
    return client.get(f"/api/attempts/{created.json()['id']}").json()


def test_photo_becomes_a_markable_still_and_cannot_be_analyzed(env, tmp_path):
    _, client, _ = env
    attempt = photo_attempt(env, tmp_path)
    assert attempt["status"] == "ready" and (attempt["width"], attempt["height"]) == (240, 600) and attempt["duration_ms"] == 1000
    assert client.post(f"/api/attempts/{attempt['id']}/analyses").status_code == 409
    frame = client.get(f"/api/attempts/{attempt['id']}/frame?ms=0")
    assert frame.status_code == 200
    decoded = cv2.imdecode(np.frombuffer(frame.content, np.uint8), cv2.IMREAD_COLOR)
    blue = decoded[SPOTS[0][1], SPOTS[0][0]].astype(int)
    assert blue[0] > 150 and blue[2] < 90                                   # the blue hold is where it was in the photo


def test_text_file_named_as_photo_fails_with_a_message(env, tmp_path):
    _, client, worker = env
    bad = tmp_path / "bad.jpg"
    bad.write_text("not an image")
    with bad.open("rb") as handle:
        created = client.post("/api/attempts", files={"file": ("bad.jpg", handle, "image/jpeg")}).json()
    worker.process_one()
    state = client.get(f"/api/attempts/{created['id']}").json()
    assert state["status"] == "failed" and "photo could not be read" in state["error"]


def test_suggest_confirm_scale_and_plan_on_a_photo(env, tmp_path):
    _, client, _ = env
    attempt = photo_attempt(env, tmp_path)
    hold_map = client.post(f"/api/attempts/{attempt['id']}/hold-maps", json={"name": "Blue", "reference_frame_ms": 0}).json()
    mid = hold_map["id"]
    assert hold_map["scale"] is None
    result = client.post(f"/api/hold-maps/{mid}/suggestions", json={"x": SPOTS[0][0] / 240, "y": SPOTS[0][1] / 600}).json()
    assert len(result["suggestions"]) == 4 and result["image"]["basis"] == "reference_frame"
    assert client.get(f"/api/hold-maps/{mid}").json()["holds"] == []                       # nothing is added until the user confirms
    assert client.post(f"/api/hold-maps/{mid}/suggestions", json={"x": 0.5, "y": 0.05}).status_code == 422

    roles = {0: ("start", "both"), 1: ("", "both"), 2: ("", "both"), 3: ("finish", "hand")}
    for index, item in enumerate(result["suggestions"]):                                   # sorted bottom first
        role, use = roles[index]
        client.post(f"/api/hold-maps/{mid}/holds", json={"x": item["x"], "y": item["y"], "radius": item["radius"], "route": "", "hold_type": "", "role": role, "use": use})
    assert client.post(f"/api/hold-maps/{mid}/suggestions", json={"x": SPOTS[0][0] / 240, "y": SPOTS[0][1] / 600}).json()["suggestions"] == []
    client.post(f"/api/hold-maps/{mid}/holds", json={"x": 0.45, "y": 0.95, "radius": 0.03, "route": "", "hold_type": "", "role": "", "use": "foot"})   # added by hand

    plan = client.get(f"/api/hold-maps/{mid}/plan?height_cm=170&wingspan_cm=172").json()
    assert plan["status"] == "setup_needed" and any("scale" in need for need in plan["needs"])
    assert client.put(f"/api/hold-maps/{mid}/scale", json={"x1": 0.5, "y1": 0.5, "x2": 0.51, "y2": 0.5, "cm": 50}).status_code == 422
    assert client.put(f"/api/hold-maps/{mid}/scale", json={"x1": 0.5, "y1": 0.1, "x2": 0.5, "y2": 0.9, "cm": 240}).status_code == 200
    plan = client.get(f"/api/hold-maps/{mid}/plan?height_cm=170&wingspan_cm=172").json()
    assert plan["status"] == "ready" and plan["body"]["arm_cm"] == pytest.approx(58.3, abs=0.1)
    assert any("average body proportions" in a for a in plan["assumptions"]) and not any("tracked limb" in a for a in plan["assumptions"])
    assert plan["candidates"][0]["steps"][-1]["limb"].endswith("hand")
    assert client.get(f"/api/hold-maps/{mid}/plan?height_cm=40&wingspan_cm=172").status_code == 422
    assert client.get(f"/api/hold-maps/{mid}").json()["scale"]["cm"] == 240


# ---- finding holds from two dragged boxes

def box_around(center, radius, image, margin=1.3):
    """The hold box a climber might drag: a little larger than the hold, as fractions of the picture."""
    height, width = image.shape[:2]
    half = radius * margin
    return ((center[0] - half) / width, (center[1] - half) / height, (center[0] + half) / width, (center[1] + half) / height)


def climb_wall():
    """Blue holds of several sizes, some half in shadow, a red hold among them, and blue holds outside the climb's region."""
    image = np.full((800, 600, 3), WALL, np.uint8)
    inside = [((150, 650), 14), ((300, 560), 22), ((200, 420), 10), ((330, 300), 18), ((180, 170), 26)]
    for index, (center, radius) in enumerate(inside):
        if index % 2:
            shaded_hold(image, center, radius, BLUE)
        else:
            cv2.circle(image, center, radius, BLUE, -1)
    cv2.circle(image, (260, 480), 16, RED, -1)
    outside = [((520, 600), 15), ((530, 200), 15)]
    for center, radius in outside:
        cv2.circle(image, center, radius, BLUE, -1)
    return image, inside, outside


def near(found, center, image, reach=10):
    height, width = image.shape[:2]
    return any(np.hypot(item["x"] * width - center[0], item["y"] * height - center[1]) <= reach for item in found)


def test_boxing_one_hold_finds_the_others_of_its_color_only_inside_the_climb():
    image, inside, outside = climb_wall()
    route = (60 / 600, 120 / 800, 400 / 600, 720 / 800)
    result = hs.suggest_in_box(image, route, box_around(*inside[1], image))
    found = result["suggestions"]
    assert result["method"] == "box-suggest-v1" and result["colored"]
    assert found[0]["sample"] and near(found[:1], inside[1][0], image)                      # the boxed hold comes first
    assert abs(found[0]["radius"] * 600 - inside[1][1]) <= 4                               # outlined to its size, shaded half included
    assert all(near(found, center, image) for center, _ in inside)                         # every blue hold of the climb, lit or shaded
    assert not near(found, (260, 480), image, 14)                                          # not the red hold
    assert not any(near(found, center, image, 20) for center, _ in outside)                # nothing outside the climb's region
    assert sum(item["sample"] for item in found) == 1


def test_a_pale_hold_on_a_white_wall_is_found_from_its_box():
    image = np.full((600, 400, 3), (236, 238, 240), np.uint8)
    pale = (235, 205, 175)                                                                  # light blue, close to the wall's white
    spots = [((120, 480), 16), ((260, 380), 20), ((150, 250), 14), ((280, 130), 18)]
    for center, radius in spots:
        cv2.circle(image, center, radius, pale, -1)
    found = hs.suggest_in_box(image, (0.05, 0.05, 0.95, 0.95), box_around(*spots[1], image))["suggestions"]
    assert all(near(found, center, image) for center, _ in spots) and len(found) == len(spots)


def test_small_holds_are_found_when_the_box_is_small():
    image = np.full((1280, 720, 3), (170, 190, 120), np.uint8)                             # a teal wall
    dark_blue = (110, 50, 30)
    spots = [((200, 1000), 6), ((350, 850), 7), ((260, 700), 5), ((420, 560), 6), ((300, 420), 8)]
    for center, radius in spots:
        cv2.circle(image, center, radius, dark_blue, -1)
    found = hs.suggest_in_box(image, (0.15, 0.25, 0.75, 0.85), box_around(*spots[0], image, 1.6))["suggestions"]
    assert all(near(found, center, image, 6) for center, _ in spots)


def test_a_black_hold_box_finds_black_holds_and_not_the_colored_panel():
    image = np.full((600, 400, 3), WALL, np.uint8)
    cv2.rectangle(image, (200, 0), (400, 600), (60, 60, 200), -1)                          # a red panel across half the region
    spots = [((100, 450), 15), ((300, 400), 18), ((120, 200), 15), ((280, 150), 14)]
    for center, radius in spots:
        cv2.circle(image, center, radius, (35, 35, 35), -1)
    result = hs.suggest_in_box(image, (0.02, 0.02, 0.98, 0.98), box_around(*spots[0], image))
    assert not result["colored"] and all(near(result["suggestions"], center, image) for center, _ in spots)
    assert all(item["radius"] * 400 < 30 for item in result["suggestions"])                 # the panel is not outlined


def test_box_suggestions_skip_existing_marks_and_refuse_unusable_boxes():
    image, inside, _ = climb_wall()
    route = (60 / 600, 120 / 800, 400 / 600, 720 / 800)
    marked = [{"x": center[0] / 600, "y": center[1] / 800, "radius": radius / 600} for center, radius in inside[:2]]
    found = hs.suggest_in_box(image, route, box_around(*inside[1], image), existing=marked)["suggestions"]
    assert not any(near(found, center, image) for center, _ in inside[:2]) and all(near(found, center, image) for center, _ in inside[2:])
    with pytest.raises(hs.SuggestionError):
        hs.suggest_in_box(image, (0.1, 0.1, 0.11, 0.11), box_around(*inside[1], image))      # a climb region too small to use
    with pytest.raises(hs.SuggestionError):
        hs.suggest_in_box(image, route, route)                                               # the hold box is the whole region


def test_box_suggestions_through_the_api(env, tmp_path):
    _, client, _ = env
    attempt = photo_attempt(env, tmp_path)
    mid = client.post(f"/api/attempts/{attempt['id']}/hold-maps", json={"name": "Blue", "reference_frame_ms": 0}).json()["id"]
    hold = (SPOTS[0][0] - 12) / 240, (SPOTS[0][1] - 12) / 600, (SPOTS[0][0] + 12) / 240, (SPOTS[0][1] + 12) / 600
    result = client.post(f"/api/hold-maps/{mid}/suggestions-in-box", json={"route": [0.05, 0.1, 0.95, 0.95], "hold": hold}).json()
    assert result["method"] == "box-suggest-v1" and len(result["suggestions"]) == 4 and result["suggestions"][0]["sample"]
    assert client.get(f"/api/hold-maps/{mid}").json()["holds"] == []                       # nothing is saved until accepted
    assert client.post(f"/api/hold-maps/{mid}/suggestions-in-box", json={"route": [0.05, 0.1, 1.5, 0.95], "hold": hold}).status_code == 422
    assert client.post(f"/api/hold-maps/{mid}/suggestions-in-box", json={"route": [0.05, 0.1, 0.06, 0.11], "hold": hold}).status_code == 422


# ---- combined wall picture

def parked_climber_frames(base, count=12, parked=9):
    """A green block stays at one place for most frames, then moves away."""
    frames, masks = [], []
    for i in range(count):
        x = 100 if i < parked else 220
        frame = base.copy()
        cv2.rectangle(frame, (x, 200), (x + 40, 320), (0, 255, 0), -1)
        mask = np.zeros(base.shape[:2], bool)
        mask[190:330, x - 10:x + 50] = True
        frames.append(frame)
        masks.append(mask)
    return frames, masks


def test_tracked_masks_remove_a_climber_who_stays_in_one_place():
    base = textured()
    frames, masks = parked_climber_frames(base)
    plain, plain_info = hs.clean_wall(frames[0], frames)
    assert plain_info["basis"] == "clean_wall_median" and plain[260, 120].tolist() == [0, 255, 0]          # the plain median keeps the ghost
    image, info = hs.clean_wall(frames[0], frames, masks)
    assert info["basis"] == "clean_wall_pose_masked" and info["never_clear_fraction"] == 0
    assert np.abs(image[260, 120].astype(int) - base[260, 120].astype(int)).max() < 12


def test_region_never_clear_is_reported_not_hidden():
    base = textured()
    frames, masks = parked_climber_frames(base, parked=12)                   # never moves away
    _, info = hs.clean_wall(frames[0], frames, masks)
    assert info["never_clear_fraction"] > 0.03 and "never clear of the climber" in info["detail"]


def test_frame_without_a_tracked_body_is_used_whole():
    assert hs.climber_mask((100, 100), {}) is None
    mask = hs.climber_mask((100, 100), {"nose": [0.5, 0.4], "left_ankle": [0.55, 0.7]})
    assert mask[50, 52] and not mask[5, 5]


def test_photo_wall_picture_is_the_photo_itself(env, tmp_path):
    _, client, _ = env
    attempt = photo_attempt(env, tmp_path)
    mid = client.post(f"/api/attempts/{attempt['id']}/hold-maps", json={"name": "Blue", "reference_frame_ms": 0}).json()["id"]
    info = client.get(f"/api/hold-maps/{mid}/wall-info").json()
    assert info["combined"] is False and info["basis"] == "reference_frame"
    assert client.get(f"/api/hold-maps/{mid}/wall-image").headers["content-type"] == "image/png"


def test_a_scale_line_is_checked_against_the_tracked_torso():
    from app.analysis import beta
    line = {"x1": 0.0, "y1": 0.0, "x2": 60 / 720, "y2": 0.0, "cm": 6.0}           # 60 px said to be 6 cm: 10 px per cm
    wrong = beta.scale_check(line, 720, 1280, 111.0)                              # an 11 cm torso cannot be right
    assert wrong["plausible"] is False and wrong["torso_cm"] == 11.1 and "probably wrong" in wrong["message"]
    right = beta.scale_check({**line, "cm": 30.0}, 720, 1280, 111.0)              # 2 px per cm: a 55 cm torso
    assert right["plausible"] is True and right["message"] is None
    assert beta.scale_check(line, 720, 1280, None) is None and beta.scale_check(None, 720, 1280, 111.0) is None


def test_compare_matches_a_problem_named_in_the_older_route_field(env, tmp_path):
    """Attempts named before the details dialog keep the problem in route_name only; Compare must still see it."""
    _, client, _ = env
    first = photo_attempt(env, tmp_path, "first.png")
    second = photo_attempt(env, tmp_path, "second.png")
    assert client.patch(f"/api/attempts/{first['id']}", json={"route_name": "Yellow V4", "climber_label": "A"}).status_code == 200
    assert client.patch(f"/api/attempts/{second['id']}", json={"problem_label": "yellow  v4", "climber_label": "a"}).status_code == 200
    result = client.get(f"/api/attempts/{first['id']}/comparison").json()
    assert result["status"] != "needs_labels"
    assert {a["id"] for a in result["attempts"]} == {first["id"], second["id"]}
