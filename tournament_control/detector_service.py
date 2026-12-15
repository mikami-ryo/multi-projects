from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .events import AppEvent
from .streamcontrol import ScoreLimitError


class _BoundedDiagnosticLog:
    """Use only modules already bundled in the original distribution."""
    def __init__(self, path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def info(self, message):
        try:
            line = message + '\n'
            if self.path.exists() and self.path.stat().st_size + len(line.encode('utf-8')) > 2 * 1024 * 1024:
                previous = self.path.with_name(self.path.name + '.1')
                oldest = self.path.with_name(self.path.name + '.2')
                if previous.exists():
                    previous.replace(oldest)
                self.path.replace(previous)
            with self.path.open('a', encoding='utf-8') as handle:
                handle.write(line)
        except OSError:
            # A full or unavailable log directory must not stop detection.
            pass


@dataclass
class MonitorState:
    phase: str = "in_match"
    game_set_count: int = 0
    results_count: int = 0
    winner_streak_winner: str = "unknown"
    winner_streak_count: int = 0
    clear_count: int = 0
    frames_since_game_set: int = 0
    frame_index: int = 0
    vs_samples: deque[tuple[float, bool, bool]] = field(default_factory=deque)
    vs_latched: bool = False
    vs_negative_since: float | None = None
    vs_negative_count: int = 0
    vs_last_event_at: float = float("-inf")



def _reset(state: MonitorState) -> None:
    state.phase = "in_match"
    state.game_set_count = 0
    state.results_count = 0
    state.winner_streak_winner = "unknown"
    state.winner_streak_count = 0
    state.clear_count = 0
    state.frames_since_game_set = 0


def _diagnostic_record(logger, kind, **fields):
    if logger is not None:
        logger.info(json.dumps({'time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                'kind': kind, **fields}, ensure_ascii=False))


class DetectorService:
    """Runs the existing OpenCV detector in a stoppable background thread."""

    def __init__(
        self,
        *,
        detector_dir: Path,
        monitor_config_path: Path,
        streamcontrol_path: Path,
        obs_host: str,
        obs_port: int,
        obs_password: str,
        source_name: str,
        write_scores: bool,
        on_log: Callable[[str], None],
        on_score: Callable[[], None],
        on_event: Callable[[AppEvent], None] | None = None,
    ):
        self.detector_dir = Path(detector_dir)
        self.monitor_config_path = Path(monitor_config_path)
        self.streamcontrol_path = Path(streamcontrol_path)
        self.obs_host = obs_host
        self.obs_port = int(obs_port)
        self.obs_password = obs_password
        self.source_name = source_name
        self.write_scores = write_scores
        self.on_log = on_log
        self.on_score = on_score
        self.on_event = on_event or (lambda event: None)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="score-detector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _emit(self, name: str, **payload) -> None:
        self.on_event(AppEvent(name=name, source="auto_monitor", payload=payload))

    def _run(self) -> None:
        import obsws_python as obs
        from score_board.AutoScoreDetector.detect_result import decode_data_url, detect_winner_from_image, load_config
        from .streamcontrol import StreamControlStore
        client = None
        logger = None
        try:
            try:
                log_dir = self.monitor_config_path.parent / 'logs'
                logger = _BoundedDiagnosticLog(log_dir / 'detector-fix4.log')
            except OSError:
                logger = None
            with self.monitor_config_path.open(encoding='utf-8') as handle:
                raw = json.load(handle)
            monitor, obs_cfg = raw['monitor'], raw['obs']
            config = load_config(self.detector_dir / 'config.json')
            client = obs.ReqClient(host=self.obs_host, port=self.obs_port, password=self.obs_password,
                                  timeout=float(obs_cfg.get('timeout_seconds', 3.0)))
            self._emit('detector.started', source_name=self.source_name)
            self.on_log(f'OBS接続: {self.obs_host}:{self.obs_port} / source={self.source_name} / v0.5.7 fix4')
            _diagnostic_record(logger, 'started', width=int(obs_cfg.get('image_width', 1280)),
                               height=int(obs_cfg.get('image_height', 720)),
                               poll_interval_ms=monitor.get('poll_interval_ms', 250),
                               vs_shape_min_score=config.get('vs_shape_min_score'),
                               vs_shape_min_iou=config.get('vs_shape_min_iou'))
            state = MonitorState()
            store = StreamControlStore(self.streamcontrol_path)
            next_trace = 0.0
            next_candidate_trace = 0.0
            previous_start = None
            while not self._stop.is_set():
                start = time.monotonic()
                interval = None if previous_start is None else (start - previous_start) * 1000
                previous_start = start
                state.frame_index += 1
                response = client.get_source_screenshot(self.source_name, obs_cfg.get('image_format', 'jpg'),
                                                       int(obs_cfg.get('image_width', 1280)),
                                                       int(obs_cfg.get('image_height', 720)),
                                                       int(obs_cfg.get('image_compression_quality', 80)))
                captured = time.monotonic()
                image = decode_data_url(response.image_data)
                result = detect_winner_from_image(image, config)
                analyzed = time.monotonic()
                action = self._process(state, result, monitor, store)
                if action:
                    self.on_log(action)
                    _diagnostic_record(logger, 'event', message=action, phase=state.phase)
                metrics = result.scene_metrics
                candidate = metrics.get('vs_template_score', 0) >= 0.40
                if analyzed >= next_trace or (candidate and analyzed >= next_candidate_trace):
                    _diagnostic_record(logger, 'candidate' if candidate else 'sample', capture_ms=round((captured - start) * 1000, 2),
                                       analysis_ms=round((analyzed - captured) * 1000, 2),
                                       interval_ms=None if interval is None else round(interval, 2),
                                       phase=state.phase, is_vs=bool(result.is_vs),
                                       vs_metrics={k: v for k, v in result.scene_metrics.items() if k.startswith('vs_')})
                    next_trace = analyzed + 5.0
                    next_candidate_trace = analyzed + 1.0
                # Keep the existing resolution and polling interval. Do not add
                # screenshot requests or speed up polling as a side effect.
                self._stop.wait(max(0.01, float(monitor.get('poll_interval_ms', 250)) / 1000))
        except Exception as exc:
            self._emit('detector.error', message=str(exc))
            self.on_log(f'Detector停止: {exc}')
            _diagnostic_record(logger, 'error', message=str(exc))
        finally:
            if client is not None:
                try:
                    client.disconnect()
                except Exception:
                    pass
            self.on_log('Detectorを停止しました。')
            self._emit('detector.stopped')

    def _process(self, state, result, monitor: dict, store) -> str | None:
        now = time.monotonic()
        window = max(1, int(monitor.get('vs_window_frames', 3)))
        required = min(window, max(1, int(monitor.get('vs_required_frames', 2))))
        strong_required = min(window, max(1, int(monitor.get('vs_strong_required_frames', 1))))
        max_age = max(0.1, float(monitor.get('vs_window_ms', 1200)) / 1000)
        present = bool(result.is_vs and not result.is_game_set and not result.is_results_screen)
        strong = present and bool(getattr(result, 'scene_metrics', {}).get('vs_strong', False))
        state.vs_samples.append((now, present, strong))
        while state.vs_samples and (len(state.vs_samples) > window or now - state.vs_samples[0][0] > max_age):
            state.vs_samples.popleft()
        if present:
            state.vs_negative_since = None
            state.vs_negative_count = 0
        else:
            if state.vs_negative_since is None:
                state.vs_negative_since = now
            state.vs_negative_count += 1
            if (state.vs_negative_count >= max(2, int(monitor.get('vs_rearm_frames', 4)))
                    and now - state.vs_negative_since >= max(0, float(monitor.get('vs_rearm_ms', 750))) / 1000):
                state.vs_latched = False
        regular_ready = sum(x[1] for x in state.vs_samples) >= required
        strong_ready = strong and sum(x[2] for x in state.vs_samples) >= strong_required
        interval_ok = now - state.vs_last_event_at >= max(0, float(monitor.get('vs_min_event_interval_ms', 2000))) / 1000
        if (present and not state.vs_latched and interval_ok and (strong_ready or regular_ready)
                and state.phase in {'in_match', 'awaiting_results', 'cooldown'}):
            previous = state.phase
            _reset(state)
            state.vs_latched = True
            state.vs_last_event_at = now
            state.vs_samples.clear()
            self._emit('screen.vs')
            level = '高確信度' if strong_ready else f'{required}回確認'
            return f'VS画面を検出しました（{level} / {previous}）。試合中への切り替え要求を送信しました。'

        if state.phase == "in_match":
            if result.is_game_set:
                state.game_set_count += 1
                if state.game_set_count >= int(monitor["consecutive_game_set_frames"]):
                    state.phase = "awaiting_results"
                    state.results_count = 0
                    state.frames_since_game_set = 0
                    self._emit("screen.game_set")
                    return "GAME SETを検出しました。結果画面を待機します。"
            else:
                state.game_set_count = 0
            return None

        if state.phase == "awaiting_results":
            if result.is_game_set:
                state.frames_since_game_set = 0
                return None
            if result.is_results_screen:
                state.results_count += 1
                if result.winner in {"left", "right"}:
                    if state.winner_streak_winner == result.winner:
                        state.winner_streak_count += 1
                    else:
                        state.winner_streak_winner = result.winner
                        state.winner_streak_count = 1
                else:
                    state.winner_streak_winner = "unknown"
                    state.winner_streak_count = 0

                if (
                    state.results_count >= int(monitor["consecutive_results_frames"])
                    and state.winner_streak_count >= int(monitor["consecutive_winner_frames"])
                    and state.winner_streak_winner in {"left", "right"}
                ):
                    winner = state.winner_streak_winner
                    state.phase = "cooldown"
                    state.clear_count = 0
                    self._emit(
                        "score.detected",
                        winner=winner,
                        player=1 if winner == "left" else 2,
                        score_written=self.write_scores,
                    )
                    if self.write_scores:
                        try:
                            store.increment_score(1 if winner == "left" else 2)
                        except ScoreLimitError as exc:
                            return f"スコアを更新しませんでした: {exc}"
                        self.on_score()
                        return f"勝者を検出し、P{1 if winner == 'left' else 2}のスコアを加算しました。"
                    return f"勝者を検出しました: {winner}（書き込みは無効）"
            else:
                state.frames_since_game_set += 1
                state.results_count = 0
                state.winner_streak_winner = "unknown"
                state.winner_streak_count = 0

            if state.frames_since_game_set >= int(monitor["results_timeout_frames"]):
                _reset(state)
                return "結果画面が見つからなかったため再待機します。"
            return None

        if state.phase == "cooldown":
            if not result.is_game_set and not result.is_results_screen:
                state.clear_count += 1
                if state.clear_count >= int(monitor["clear_match_frames"]):
                    _reset(state)
                    return "次のゲームを検出できる状態に戻りました。"
            else:
                state.clear_count = 0
            return None

        _reset(state)
        return None
