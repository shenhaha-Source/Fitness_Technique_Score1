"""Exercise counting across posture changes and dropped detections."""

import importlib
import io
import json
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np

import db
from student_view import BaseTestPage, FaceScorePage, PullUpTestPage, PushupTestPage, SquatTestPage


def setUpModule():
    global server
    with tempfile.TemporaryDirectory() as temp_dir:
        with patch.object(db, "DB_PATH", str(Path(temp_dir) / "record.db")):
            server = importlib.import_module("server")


class ExerciseCountingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ok, image = cv2.imencode(".jpg", np.zeros((8, 8, 3), dtype=np.uint8))
        assert ok
        cls.image = image.tobytes()

    def setUp(self):
        self.session = server.SessionState()
        self.now = 0
        clock = patch.object(server, "time", SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)

    def frame(self, landmarks=None, image=None, dt=0.2, screen=None):
        self.now += dt
        if image is None:
            image = self.image
        input_stream = io.BytesIO(len(image).to_bytes(4, "big") + image)
        output_stream = io.BytesIO()
        connection = SimpleNamespace(recv=input_stream.read, sendall=output_stream.write)
        poses = [] if landmarks is None else [landmarks]
        result = SimpleNamespace(pose_landmarks=poses if screen is None else [screen], pose_world_landmarks=poses)
        with patch.object(server, "pose_detector", Mock(**{"detect.return_value": result})):
            server._handle_image_frame(connection, self.session, mode=0)
        return json.loads(output_stream.getvalue())

    @staticmethod
    def pose(**groups):
        points = [SimpleNamespace(x=i / 100, y=0.5, z=0.0) for i in range(33)]
        point_groups = {"nose": (0,), "shoulders": (11, 12), "wrists": (15, 16),
                        "hips": (23, 24), "knees": (25, 26)}
        for group, y in groups.items():
            for index in point_groups[group]:
                points[index].y = y
        return points

    def squat_pose(self, angle, rotation=0, other_angle=None, right_visibility=1):
        points = self.pose()
        rotation = math.radians(rotation)
        for side, bend, visibility in (
            (0, angle, 1),
            (1, angle if other_angle is None else other_angle, right_visibility),
        ):
            knee_x = side * 0.24
            bend = math.radians(bend)
            horizontal = 0.4 * math.sin(bend)
            points[23 + side] = SimpleNamespace(x=knee_x + horizontal * math.sin(rotation),
                                               y=0.4 * math.cos(bend), z=horizontal * math.cos(rotation),
                                               visibility=visibility)
            points[11 + side] = SimpleNamespace(x=points[23 + side].x,
                                               y=points[23 + side].y - 0.5,
                                               z=points[23 + side].z, visibility=visibility)
            points[25 + side] = SimpleNamespace(x=knee_x, y=0, z=0, visibility=visibility)
            points[27 + side] = SimpleNamespace(x=knee_x, y=0.4, z=0, visibility=visibility)
        return points

    def prepare(self, pose):
        for _ in range(7):
            result = self.frame(pose)
        self.assertIn("准备就绪", result["tip"])

    def squat_frames(self, *angles, rotation=0):
        return [self.frame(self.squat_pose(angle, rotation))["count"] for angle in angles]

    def test_squat_counts_a_complete_cycle_from_front_and_side(self):
        for rotation in (0, 45, 90):
            with self.subTest(rotation=rotation):
                self.session.reset_test(server.TEST_SQUAT)
                # Includes an initial seated pose and only one frame at each exact threshold.
                self.assertEqual(self.squat_frames(130, 130), [0, 0])
                self.prepare(self.squat_pose(170, rotation))
                counts = self.squat_frames(140, 134, 149, 157,
                                           170, 140, 134, 152, 160, 170, rotation=rotation)
                self.assertEqual(counts, [0] * 3 + [1] * 5 + [2, 2])
                self.assertEqual(self.session.stop_test()[1], 2)

    def test_squat_ignores_one_frame_spikes_and_asymmetric_pose(self):
        self.session.reset_test(server.TEST_SQUAT)
        self.prepare(self.squat_pose(170))
        self.assertEqual(self.squat_frames(170, 170, 120, 170, 170), [0] * 5)
        for _ in range(2):
            self.frame(self.squat_pose(130, other_angle=175))
        self.assertEqual(self.squat_frames(170, 170), [0, 0])
        self.assertEqual(self.squat_frames(134, 134, 165, 136, 136, 165, 165),
                         [0, 0, 0, 0, 0, 0, 1])

    def test_squat_handles_occluded_leg_and_tracking_loss(self):
        self.session.reset_test(server.TEST_SQUAT)
        standing = self.squat_pose(170, rotation=90, other_angle=110, right_visibility=0.2)
        shallow = self.squat_pose(133, rotation=90, other_angle=175, right_visibility=0.2)
        self.prepare(standing)
        for pose in (shallow, shallow, None, standing):
            self.assertEqual(self.frame(pose)["count"], 0)
        self.assertEqual(self.frame(standing)["count"], 1)
        for pose in (standing, shallow, shallow):
            self.frame(pose)
        self.assertEqual(self.frame(dt=1.0)["count"], 1)
        self.assertEqual(self.frame(standing)["count"], 1)
        self.assertEqual(self.frame(standing)["count"], 1)
        for response in (self.frame(), self.frame(standing[:20]), self.frame(image=b"")):
            self.assertFalse(response["success"])
            self.assertEqual((response["count"], response["score"]), (1, 3.3))
        self.session.reset_test(server.TEST_SQUAT)
        self.assertEqual(self.frame()["count"], 0)

    def push_pose(self, angle, standing=False, left_visibility=1):
        points = self.pose()
        height = 0.6 * math.sin(math.radians(angle / 2))
        for side in (0, 1):
            for index, x, y in (
                (11, 0, -height), (13, 0.3 * math.cos(math.radians(angle / 2)), -height / 2),
                (15, 0, 0), (23, 0.5, -height * 0.6), (27, 1.25, 0)
            ):
                if standing:
                    x, y = -y, x
                points[index + side] = SimpleNamespace(
                    x=x, y=y, z=side * 0.25, visibility=left_visibility if not side else 1)
        return points

    def test_pushup_accepts_smaller_range_but_counts_only_once(self):
        self.session.reset_test(server.TEST_PUSHUP)
        self.prepare(self.push_pose(150, left_visibility=0.1))
        counts = [self.frame(self.push_pose(angle, left_visibility=0.1))["count"]
                  for angle in (115, 105, 140, 150, 150)]
        self.assertEqual(counts, [0, 0, 0, 1, 1])
        self.assertEqual(self.frame()["count"], 1)

    def test_walking_then_first_squat(self):
        self.session.reset_test(server.TEST_SQUAT)
        top, low = self.squat_pose(170), self.squat_pose(130)
        # 先在电脑前站稳，再走到运动位置。世界坐标不随人在画面中平移。
        self.prepare(top)
        for i, pose in enumerate((low, low, top, top) * 3):
            screen = self.squat_pose(130 if pose is low else 170)
            for point in screen:
                point.x += 0.18 * (i + 1)
            self.assertEqual(self.frame(pose, screen=screen)["count"], 0)
        self.prepare(top)
        self.assertEqual(self.squat_frames(130, 130, 130, 170, 170), [0, 0, 0, 0, 1])

    def test_pushup_ignores_walking_setup_and_standing_mid_rep(self):
        self.session.reset_test(server.TEST_PUSHUP)
        top, low = self.push_pose(160), self.push_pose(95)
        for angle in [160] * 8 + [95, 95, 160, 160] * 3:
            self.assertEqual(self.frame(self.push_pose(angle, standing=True))["count"], 0)
        for pose in (top, top, low, low, top, top):
            self.assertEqual(self.frame(pose)["count"], 0)
        self.prepare(top)
        for pose in (low, low, top):
            self.assertEqual(self.frame(pose)["count"], 0)
        self.assertEqual(self.frame(top)["count"], 1)
        for pose in (top, low, low, self.push_pose(160, standing=True), top, top):
            self.assertEqual(self.frame(pose)["count"], 1)
        self.prepare(top)
        for pose in (low, low, top, top):
            result = self.frame(pose)
        self.assertEqual(result["count"], 2)

    def test_angle_change_without_descent_and_fast_noise(self):
        for kind, top, low in ((server.TEST_SQUAT, self.squat_pose(170), self.squat_pose(125)),
                               (server.TEST_PUSHUP, self.push_pose(160), self.push_pose(100))):
            self.session.reset_test(kind)
            self.prepare(top)
            for pose in (low, low, top, top):
                self.assertEqual(self.frame(pose, screen=top)["count"], 0)
            for pose in (low, low, top, top):
                self.assertEqual(self.frame(pose, dt=0.04)["count"], 0)

    def test_tracking_loss_during_pushup_discards_only_unfinished_rep(self):
        self.session.reset_test(server.TEST_PUSHUP)
        top, low = self.push_pose(160), self.push_pose(100)
        self.prepare(top)
        for pose in (low, low, top, top, top, low, low):
            self.frame(pose)
        for result in (self.frame(image=b"", dt=1), self.frame(top), self.frame(top)):
            self.assertEqual((result["count"], result["score"]), (1, 4.0))
        self.assertNotIn("准备就绪", result["tip"])

    def test_repeated_squats_at_different_frame_rates(self):
        for fps in (5, 15, 30):
            with self.subTest(fps=fps):
                self.session.reset_test(server.TEST_SQUAT)
                for i in range(5 * fps):
                    t = i / fps
                    angle = 170 if t < 1.4 else 150 + 20 * math.cos((t - 1.4) * math.pi * 1.25)
                    result = self.frame(self.squat_pose(angle), dt=1 / fps)
                self.assertEqual(result["count"], 2)

    def test_fast_repetitions_with_sparse_frames(self):
        for fps, period in ((5, 0.9), (8, 1.0), (15, 0.9)):
            for squat in (True, False):
                with self.subTest(fps=fps, squat=squat):
                    counter = server.MotionCounter(squat)
                    for i in range(int((2 + 5 * period) * fps)):
                        now = i / fps
                        cycles = min(5, max(0, (now - 1.5) / period))
                        depth = (1 - math.cos(2 * math.pi * cycles)) / 2
                        pose = (self.squat_pose(170 - 50 * depth) if squat
                                else self.push_pose(160 - 65 * depth))
                        counter.update(pose, pose, 1, now)
                    self.assertEqual(counter.count, 5)

    def test_partial_pushup_return_does_not_count(self):
        self.session.reset_test(server.TEST_PUSHUP)
        self.prepare(self.push_pose(160))
        for angle in (95, 95, 135, 135, 140, 140, 95, 95):
            self.assertEqual(self.frame(self.push_pose(angle))["count"], 0)

    def test_brief_arm_occlusion_does_not_switch_sides(self):
        self.session.reset_test(server.TEST_PUSHUP)
        top, low = self.push_pose(160), self.push_pose(100)
        self.prepare(top)
        self.frame(low)
        self.frame(low)
        self.assertFalse(self.frame(self.push_pose(160, left_visibility=0.1))["success"])
        self.assertEqual(self.frame(top)["count"], 0)
        self.assertEqual(self.frame(top)["count"], 1)

    def test_pull_up_counts_on_return_to_hang(self):
        self.session.reset_test(server.TEST_PULL_UP)
        hang = self.pose(nose=0.40, shoulders=0.55, wrists=0.20)
        top = self.pose(nose=0.24, shoulders=0.33, wrists=0.20)
        with patch.object(server, "calc_angle", return_value=125):
            for _ in range(server.PU_GRIP_CONFIRM_FRAMES):
                self.assertEqual(self.frame(hang)["count"], 0)
        self.assertTrue(self.session.pu_grip_started)
        with patch.object(server, "calc_angle", return_value=105):
            for _ in range(server.PU_DEBOUNCE_FRAMES):
                self.assertEqual(self.frame(top)["count"], 0)
        with patch.object(server, "calc_angle", return_value=125):
            self.assertEqual(self.frame(hang)["count"], 0)
            self.assertEqual(self.frame(hang)["count"], 1)
            self.assertEqual(self.frame(hang)["count"], 1)
        self.assertEqual(self.frame()["count"], 1)

    def test_preview_keeps_displayed_result_during_missing_pose(self):
        response = {"success": False, "tip": "未检测到", "count": 0, "score": None}
        page = Mock(is_running=True, test_type=server.TEST_SQUAT, auto_stopped=False)
        page.cap.read.return_value = (True, object())
        page.sv.send_image_frame.return_value = response
        page.img_label.winfo_width.return_value = 1
        page.img_label.winfo_height.return_value = 1
        BaseTestPage.update_frame(page)
        page.on_frame_result.assert_not_called()
        page.hint.config.assert_called_once_with(text="未检测到")
        page.after.assert_called_once()

    def preview_page(self, page_class, test_type):
        page = Mock(is_running=True, test_type=test_type, auto_stopped=False,
                    result_label=page_class.result_label, _display_count=0, _display_score=None,
                    _target=30)
        page.cap.read.return_value = (True, object())
        page.img_label.winfo_width.return_value = 1
        page.img_label.winfo_height.return_value = 1
        page.on_frame_result.side_effect = lambda res, frame: page_class.on_frame_result(page, res, frame)
        page.render_result.side_effect = lambda: page_class.render_result(page)
        page.on_start.side_effect = lambda: page_class.on_start(page)
        page.on_stop.side_effect = lambda: page_class.on_stop(page)
        return page

    def test_all_exercise_pages_keep_counts_scores_and_audio_monotonic(self):
        for page_class, test_type in ((PullUpTestPage, server.TEST_PULL_UP),
                                      (SquatTestPage, server.TEST_SQUAT),
                                      (PushupTestPage, server.TEST_PUSHUP)):
            with self.subTest(page=page_class.__name__):
                page = self.preview_page(page_class, test_type)
                expected = [(4, 40), (4, 40), (4, 40), (4, 40), (5, 50)]
                frames = [(True, 4, 40), (False, 0, 0), (True, 0, 0),
                          (True, 4, None), (True, 5, 50)]
                for (success, count, score), (display_count, display_score) in zip(frames, expected):
                    page.sv.send_image_frame.return_value = {"success": success, "count": count, "score": score}
                    BaseTestPage.update_frame(page)
                    page.info.config.assert_called_with(
                        text=f"{page_class.result_label}：{display_count}个 | 得分：{display_score}分")
                self.assertEqual(page.sv.audio.play.call_args_list, [call("beep"), call("count_05")])

    def test_face_page_keeps_best_visible_score_until_the_next_test(self):
        page = self.preview_page(FaceScorePage, server.TEST_FACE)
        for success, score, expected in ((True, 73.5, 73.5), (False, 0, 73.5),
                                         (True, 0, 73.5), (True, 72, 73.5), (True, 77, 77)):
            page.sv.send_image_frame.return_value = {"success": success, "score": score}
            BaseTestPage.update_frame(page)
            page.info.config.assert_called_with(text=f"颜值分数：{expected:.1f}（趣味，不计入成绩）")

        BaseTestPage.stop(page)
        page.info.config.assert_called_with(text="颜值分数：77.0（趣味，不计入成绩）")
        page.after_cancel.assert_called_once_with(page.after.return_value)
        with patch("student_view.cv2.VideoCapture", return_value=Mock(**{"isOpened.return_value": True})):
            BaseTestPage.start(page)
        self.assertIsNone(page._display_score)
        page.info.config.assert_called_with(text="颜值分数：计算中...")
