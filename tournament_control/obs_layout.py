from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .detector_service import _BoundedDiagnosticLog

from .events import AppEvent, EventBus
from .models import AppSettings


SOURCE_FIELDS = {
    "game": "obs_game_source_name",
    "player1": "obs_player1_source_name",
    "player2": "obs_player2_source_name",
}

WRITABLE_TRANSFORM_FIELDS = {
    "alignment",
    "boundsAlignment",
    "boundsHeight",
    "boundsType",
    "boundsWidth",
    "cropBottom",
    "cropLeft",
    "cropRight",
    "cropTop",
    "positionX",
    "positionY",
    "rotation",
    "scaleX",
    "scaleY",
}

SCENE_ITEM_ID_FIELD = "_sceneItemId"
SCENE_ITEM_INDEX_FIELD = "_sceneItemIndex"
SOURCE_NAME_FIELD = "_sourceName"
SOURCE_OCCURRENCE_FIELD = "_sourceOccurrence"
SOURCE_WIDTH_FIELD = "_sourceWidth"
SOURCE_HEIGHT_FIELD = "_sourceHeight"
CANVAS_WIDTH_FIELD = "_canvasWidth"
CANVAS_HEIGHT_FIELD = "_canvasHeight"
SCENE_ITEM_ENABLED_FIELD = "_sceneItemEnabled"


def obs_connection(settings: AppSettings) -> dict:
    return {
        "host": settings.obs_host,
        "port": settings.obs_port,
        "password": settings.obs_password,
    }


def layout_sources(settings: AppSettings) -> dict[str, str]:
    return {
        key: str(getattr(settings, field_name, "")).strip()
        for key, field_name in SOURCE_FIELDS.items()
        if str(getattr(settings, field_name, "")).strip()
    }


def _client(connection: dict):
    import obsws_python as obs

    return obs.ReqClient(
        host=str(connection.get("host", "localhost")),
        port=int(connection.get("port", 4455)),
        password=str(connection.get("password", "")),
        timeout=3.0,
    )


def sanitize_transform(transform: dict) -> dict:
    sanitized = {
        key: value
        for key, value in transform.items()
        if key in WRITABLE_TRANSFORM_FIELDS and isinstance(value, (str, int, float, bool))
    }
    # OBS commonly reports 0 for bounds dimensions when bounds are disabled,
    # but SetSceneItemTransform rejects values below 1 even in that mode.
    # Omitting invalid dimensions preserves OBS's current harmless value while
    # still applying the saved bounds type and all other transform properties.
    for field in ("boundsWidth", "boundsHeight"):
        value = sanitized.get(field)
        if isinstance(value, (int, float)) and value < 1:
            sanitized.pop(field)
    return sanitized


def _item_value(item: object, *names: str):
    for name in names:
        if isinstance(item, dict) and name in item:
            return item[name]
        if hasattr(item, name):
            return getattr(item, name)
    return None


def _scene_items(client: object, scene_name: str) -> list[object]:
    """Return items for either a regular OBS scene or an OBS group."""
    try:
        response = client.get_scene_item_list(scene_name)
    except Exception as scene_error:
        get_group_items = getattr(client, "get_group_scene_item_list", None)
        if not get_group_items:
            raise scene_error
        response = get_group_items(scene_name)
    items = getattr(response, "scene_items", None)
    if items is None and isinstance(response, dict):
        items = response.get("sceneItems", response.get("scene_items"))
    return list(items or [])


def _scene_item_records(client: object, scene_name: str) -> list[dict]:
    records = []
    for item in _scene_items(client, scene_name):
        item_id = _item_value(item, "sceneItemId", "scene_item_id")
        source_name = _item_value(item, "sourceName", "source_name")
        item_index = _item_value(item, "sceneItemIndex", "scene_item_index")
        item_enabled = _item_value(item, "sceneItemEnabled", "scene_item_enabled")
        if item_id is None or source_name is None:
            continue
        records.append(
            {
                "sceneItemId": int(item_id),
                "sourceName": str(source_name),
                "sceneItemIndex": int(item_index) if item_index is not None else None,
                "sceneItemEnabled": bool(item_enabled) if item_enabled is not None else True,
            }
        )
    return records


def _matching_records(records: list[dict], source_name: str) -> list[dict]:
    matches = [item for item in records if item["sourceName"] == source_name]
    return sorted(
        matches,
        key=lambda item: (
            item["sceneItemIndex"] is None,
            item["sceneItemIndex"] if item["sceneItemIndex"] is not None else 0,
            item["sceneItemId"],
        ),
    )


def _source_occurrences(sources: dict[str, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    occurrences = {}
    for key, source_name in sources.items():
        occurrence = counts.get(source_name, 0)
        occurrences[key] = occurrence
        counts[source_name] = occurrence + 1
    return occurrences


def _resolve_saved_item(records, name, saved):
    saved_name = saved.get('_sourceName', name)
    if saved_name != name:
        raise ValueError(f'ソース名が保存時から変更されています: {saved_name} → {name}。レイアウトを再保存してください。')
    matches = _matching_records(records, name)
    saved_id = saved.get('_sceneItemId')
    for item in matches:
        if item['sceneItemId'] == saved_id:
            return item['sceneItemId']
    # Layer order is not an identity: never guess between duplicate names.
    if len(matches) == 1:
        return matches[0]['sceneItemId']
    if not matches:
        raise ValueError(f'OBSソースが見つかりません: {name}。対象シーンとソース名を確認してください。')
    raise ValueError(f'同名ソース「{name}」をIDで識別できません。レイアウトを再保存してください。')


def _video_canvas_size(client: object) -> tuple[float, float]:
    """Return OBS base canvas size, with the app's 1280x720 design as fallback."""
    getter = getattr(client, "get_video_settings", None)
    if getter:
        try:
            response = getter()
            width = _item_value(response, "baseWidth", "base_width")
            height = _item_value(response, "baseHeight", "base_height")
            if float(width) > 0 and float(height) > 0:
                return float(width), float(height)
        except (AttributeError, TypeError, ValueError):
            pass
        except Exception:
            # Layout capture should still work with older OBS/websocket versions.
            pass
    return 1280.0, 720.0


def _positive_number(value: object, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return number if number > 0 else fallback


def layout_preview_entries(layout: dict[str, dict]) -> list[dict]:
    """Convert a saved OBS profile into canvas-normalized preview rectangles.

    Preview metadata is intentionally stored with underscore-prefixed keys, so
    older profiles remain valid and OBS never receives these values when the
    writable transform is restored.
    """
    entries = []
    for key, transform in layout.items():
        if not isinstance(transform, dict):
            continue
        canvas_width = _positive_number(transform.get(CANVAS_WIDTH_FIELD), 1280.0)
        canvas_height = _positive_number(transform.get(CANVAS_HEIGHT_FIELD), 720.0)
        scale_x = abs(_positive_number(transform.get("scaleX"), 1.0))
        scale_y = abs(_positive_number(transform.get("scaleY"), 1.0))
        source_width = _positive_number(
            transform.get(SOURCE_WIDTH_FIELD),
            canvas_width if key == "game" else canvas_width * 0.25,
        )
        source_height = _positive_number(
            transform.get(SOURCE_HEIGHT_FIELD),
            canvas_height if key == "game" else canvas_height * 0.25,
        )
        cropped_width = max(
            1.0,
            source_width
            - max(0.0, float(transform.get("cropLeft", 0) or 0))
            - max(0.0, float(transform.get("cropRight", 0) or 0)),
        )
        cropped_height = max(
            1.0,
            source_height
            - max(0.0, float(transform.get("cropTop", 0) or 0))
            - max(0.0, float(transform.get("cropBottom", 0) or 0)),
        )
        bounds_type = str(transform.get("boundsType", "OBS_BOUNDS_NONE"))
        if bounds_type != "OBS_BOUNDS_NONE":
            width = _positive_number(transform.get("boundsWidth"), cropped_width * scale_x)
            height = _positive_number(transform.get("boundsHeight"), cropped_height * scale_y)
        else:
            width = cropped_width * scale_x
            height = cropped_height * scale_y

        x = float(transform.get("positionX", 0) or 0)
        y = float(transform.get("positionY", 0) or 0)
        alignment = int(transform.get("alignment", 5) or 0)
        if alignment & 2:  # OBS_ALIGN_RIGHT
            x -= width
        elif not alignment & 1:  # centered horizontally
            x -= width / 2
        if alignment & 8:  # OBS_ALIGN_BOTTOM
            y -= height
        elif not alignment & 4:  # centered vertically
            y -= height / 2

        entries.append(
            {
                "key": key,
                "source": str(transform.get(SOURCE_NAME_FIELD, key)),
                "x": x / canvas_width,
                "y": y / canvas_height,
                "width": width / canvas_width,
                "height": height / canvas_height,
                "layer": int(transform.get(SCENE_ITEM_INDEX_FIELD, 0) or 0),
                "enabled": bool(transform.get(SCENE_ITEM_ENABLED_FIELD, True)),
            }
        )
    # Paint the bottom items first so upper layers cover them.
    return sorted(entries, key=lambda entry: entry["layer"])


def capture_scene_layout(connection, scene_name, sources, *, client_factory=_client):
    scene_name = scene_name.strip()
    if not scene_name or not sources:
        raise ValueError('対象シーンと少なくとも1つの対象ソース名を入力してください。')
    with _layout_io_lock:
        client = client_factory(connection)
        try:
            records = _ordered_records(client, scene_name)
            canvas_w, canvas_h = _video_canvas_size(client)
            occurrences = _source_occurrences(sources)
            layout = {}
            for key, name in sources.items():
                matches = _matching_records(records, name)
                occurrence = occurrences[key]
                if occurrence >= len(matches):
                    raise ValueError(f'OBS上のソース「{name}」が不足しています（必要数: {occurrence + 1}）。')
                item = matches[occurrence]
                raw = dict(client.get_scene_item_transform(scene_name, item['sceneItemId']).scene_item_transform)
                saved = sanitize_transform(raw)
                saved.update(_sceneItemId=item['sceneItemId'],
                             _sceneItemIndex=item['sceneItemIndex'],
                             _sourceName=name, _sourceOccurrence=occurrence,
                             _sourceWidth=_positive_number(raw.get('sourceWidth'), canvas_w),
                             _sourceHeight=_positive_number(raw.get('sourceHeight'), canvas_h),
                             _canvasWidth=canvas_w, _canvasHeight=canvas_h,
                             _sceneItemEnabled=item['sceneItemEnabled'],
                             _sceneName=scene_name)
                layout[key] = saved
            # Store every scene item, including scoreboard and transition.
            next(iter(layout.values()))['_sceneOrder'] = [
                {'_sceneItemId': r['sceneItemId'], '_sourceName': r['sourceName'],
                 '_sceneItemIndex': r['sceneItemIndex']} for r in records]
            return layout
        finally:
            disconnect = getattr(client, 'disconnect', None)
            if disconnect:
                disconnect()


def apply_scene_layout(connection, scene_name, sources, layout, *, client_factory=_client, client=None):
    scene_name = scene_name.strip()
    if not scene_name or not layout:
        raise ValueError('対象シーンと保存済みレイアウトが必要です。')
    owns_client = client is None
    with _layout_io_lock:
        client = client if client is not None else client_factory(connection)
        try:
            records = _ordered_records(client, scene_name)
            plan, used = [], set()
            order_snapshot = None
            if set(sources) != set(layout):
                raise ValueError('保存時と対象ソースの構成が異なります。レイアウトを再保存してください。')
            for key, saved in layout.items():
                if not isinstance(saved, dict):
                    raise ValueError('保存レイアウトの形式が不正です。再保存してください。')
                if saved.get('_sceneName', scene_name) != scene_name:
                    raise ValueError('保存時と対象シーンが異なります。レイアウトを再保存してください。')
                name = str(sources.get(key, '')).strip()
                if not name:
                    raise ValueError(f'対象ソースの設定がありません: {key}')
                item_id = _resolve_saved_item(records, name, saved)
                if item_id in used:
                    raise ValueError('複数の役割が同じシーンアイテムを参照しています。再保存してください。')
                used.add(item_id)
                plan.append((item_id, saved))
                if '_sceneOrder' in saved:
                    order_snapshot = saved['_sceneOrder']
            if not plan:
                raise ValueError('適用できるソース配置がありません。')
            current = [r['sceneItemId'] for r in records]
            if order_snapshot is not None:
                if not isinstance(order_snapshot, list) or not order_snapshot:
                    raise ValueError('保存されたソース順序の形式が不正です。')
                saved_ids = [_resolve_saved_item(records, r['_sourceName'], r) for r in order_snapshot]
                if len(set(saved_ids)) != len(saved_ids):
                    raise ValueError('保存されたソース順序に重複があります。再保存してください。')
                # Keep sources added since capture in their current slots.
                known = set(saved_ids)
                ordered = iter(saved_ids)
                desired = [next(ordered) if i in known else i for i in current]
            else:
                # Legacy profiles: construct the complete permutation first,
                # rather than moving only three items and displacing others.
                desired = [None] * len(current)
                slotted = set()
                for item_id, saved in plan:
                    index = saved.get('_sceneItemIndex')
                    if isinstance(index, int) and index >= 0:
                        index = min(index, len(current) - 1)
                        if desired[index] is not None:
                            raise ValueError('保存されたソース順序が競合しています。再保存してください。')
                        desired[index] = item_id
                        slotted.add(item_id)
                remaining = iter(i for i in current if i not in slotted)
                desired = [next(remaining) if i is None else i for i in desired]
            # All identities and ordering are validated before the first write.
            changes = []
            for item_id, saved in plan:
                actual = dict(client.get_scene_item_transform(scene_name, item_id).scene_item_transform)
                changes.append((item_id, _transform_changes(actual, sanitize_transform(saved))))
            _overlay_orders.pop(_scene_key(connection, scene_name), None)
            for item_id, delta in changes:
                if delta:
                    client.set_scene_item_transform(scene_name, item_id, delta)
            _restore_order(client, scene_name, desired)
            return len(plan)
        finally:
            if owns_client:
                disconnect = getattr(client, 'disconnect', None)
                if disconnect:
                    disconnect()


def _ordered_records(client, scene):
    return sorted(_scene_item_records(client, scene),
                  key=lambda r: (r['sceneItemIndex'] is None,
                                 r['sceneItemIndex'] or 0, r['sceneItemId']))


def _restore_order(client, scene, desired):
    current = [r['sceneItemId'] for r in _ordered_records(client, scene)]
    if current == desired:
        return
    if set(current) != set(desired):
        raise RuntimeError('OBSのソース構成が適用中に変更されました。再試行してください。')
    for index, item_id in enumerate(desired):
        if current[index] == item_id:
            continue
        client.set_scene_item_index(scene, item_id, index)
        current.remove(item_id)
        current.insert(index, item_id)
    actual = [r['sceneItemId'] for r in _ordered_records(client, scene)]
    if actual != desired:
        raise RuntimeError('OBSのソース順序が適用中に変更されました。再試行してください。')


def _transform_changes(current, desired):
    changes = {}
    for key, value in desired.items():
        actual = current.get(key)
        if isinstance(value, (int, float)) and isinstance(actual, (int, float)):
            equal = math.isclose(value, actual, rel_tol=1e-6, abs_tol=1e-4)
        else:
            equal = actual == value
        if not equal:
            changes[key] = value
    return changes


def _scene_key(connection, scene):
    return (connection.get('host', 'localhost'), connection.get('port', 4455), scene)


def _restore_transition_layers():
    with _layout_io_lock:
        if _active_transitions:
            return
        pending = list(_overlay_orders.items())
        _overlay_orders.clear()
        for _, (connection, scene, before, after, log) in pending:
            client = None
            try:
                client = _client(connection)
                current = [r['sceneItemId'] for r in _ordered_records(client, scene)]
                if current == after:
                    _restore_order(client, scene, before)
            except Exception as exc:
                log(f'トランジション終了後のソース順序の復元に失敗しました: {exc}')
            finally:
                if client is not None:
                    try:
                        client.disconnect()
                    except Exception:
                        pass


_layout_io_lock = threading.RLock()
_active_transitions = {}
_overlay_orders = {}

def _layout_trace(self, kind, **fields):
    try:
        path = getattr(self.state_store, 'path', None)
        if path is None:
            return
        if not hasattr(self, '_layout_diagnostic_log'):
            self._layout_diagnostic_log = _BoundedDiagnosticLog(Path(path).parent / 'logs/obs-layout-fix4.log')
        self._layout_diagnostic_log.info(json.dumps(
            {'time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'kind': kind, **fields},
            ensure_ascii=False))
    except (OSError, ValueError, TypeError):
        pass

class ObsLayoutController:
    """Applies the latest requested OBS layout without accumulating stale work."""

    def __init__(self, event_bus: EventBus, settings: AppSettings, state_store) -> None:
        self.settings = settings
        self.state_store = state_store
        self._condition = threading.Condition()
        self._pending_request: tuple[str, AppSettings, float, int, bool, bool] | None = None
        self._transition_generation = 0
        self._closed = False
        self._obs_client = None
        self._log: Callable[[str], None] = lambda _line: None
        self._unsubscribe = event_bus.subscribe(self.handle)
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="obs-layout-worker",
            daemon=True,
        )
        self._worker.start()

    def close(self) -> None:
        self._unsubscribe()
        with self._condition:
            self._closed = True
            self._pending_request = None
            self._transition_generation += 1
            self._condition.notify_all()
        self._worker.join(timeout=2.0)
        if not self._worker.is_alive():
            self._disconnect_client()

    def update_settings(self, settings: AppSettings) -> None:
        self.settings = settings
        self._cancel_pending_transition()

    def set_log_callback(self, callback: Callable[[str], None]) -> None:
        self._log = callback

    def handle(self, event: AppEvent) -> None:
        if event.name in {'screen.vs', 'screen.game_set'}:
            mode = self.state_store.read().get('mode')
            enabled = self._enabled(self.settings)
            _layout_trace(self, 'received', event=event.name, mode=mode, enabled=enabled)
            if mode != 'automatic':
                self._log(f'{event.name}を検出しましたが、手動固定中のため自動切り替えを停止しています。「自動切り替え」を選択してください。')
                _layout_trace(self, 'skipped', event=event.name, reason='manual_mode')
            elif not enabled:
                self._log(f'{event.name}を検出しましたが、OBSレイアウト自動切り替えの設定が無効です。')
                _layout_trace(self, 'skipped', event=event.name, reason='layout_disabled')
        if self.state_store.read().get("mode") != "automatic":
            return
        if event.name == "screen.vs":
            delay = 0.0 if event.payload.get("_transition_ready") else self.settings.transition_in_game_layout_delay
            self._schedule_apply(
                "in_game",
                delay,
                transition_active=bool(event.payload.get("_transition_ready")),
            )
        elif event.name == "screen.game_set":
            delay = 0.0 if event.payload.get("_transition_ready") else self.settings.transition_between_game_layout_delay
            self._schedule_apply(
                "between_game",
                delay,
                transition_active=bool(event.payload.get("_transition_ready")),
            )

    def _cancel_pending_transition(self) -> None:
        with self._condition:
            self._transition_generation += 1
            self._pending_request = None
            self._condition.notify_all()

    def _schedule_apply(
        self,
        scene: str,
        delay: float,
        *,
        automatic: bool = True,
        transition_active: bool = False,
    ) -> None:
        settings = self.settings
        if not self._enabled(settings):
            return
        delay = max(0.0, float(delay))
        with self._condition:
            self._transition_generation += 1
            generation = self._transition_generation
            self._pending_request = (
                scene,
                settings,
                time.monotonic() + delay,
                generation,
                automatic,
                transition_active,
            )
            self._condition.notify_all()
        if delay > 0:
            self._log(f"OBS {self._scene_label(scene)}配置を{delay:g}秒後に切り替えます。")

    @staticmethod
    def _enabled(settings: AppSettings) -> bool:
        return bool(
            settings.obs_layout_enabled
            and settings.scoreboard_design == "aya"
            and settings.player_camera_enabled
        )

    @staticmethod
    def _scene_label(scene: str) -> str:
        return "試合間" if scene == "between_game" else "試合中"

    def apply_async(self, scene: str) -> None:
        """Apply immediately for the manual fallback controls."""
        self._schedule_apply(scene, 0.0, automatic=False)

    def _worker_loop(self):
        while True:
            with self._condition:
                while not self._closed and self._pending_request is None:
                    self._condition.wait()
                if self._closed:
                    return
                scene, settings, due_at, generation, automatic, transition_active = self._pending_request
                remaining = due_at - time.monotonic()
                if remaining > 0:
                    self._condition.wait(timeout=remaining)
                    continue
                self._pending_request = None
            started = time.monotonic()
            try:
                with _layout_io_lock:
                    with self._condition:
                        if self._closed or generation != self._transition_generation:
                            continue
                    if automatic and self.state_store.read().get('mode') != 'automatic':
                        _layout_trace(self, 'skipped', scene=scene, reason='mode_changed_to_manual')
                        continue
                    if not self._enabled(settings):
                        _layout_trace(self, 'skipped', scene=scene, reason='layout_disabled')
                        continue
                    _layout_trace(self, 'applying', scene=scene, request=generation, automatic=automatic)
                    self._log(f'OBS {self._scene_label(scene)}配置の切り替えを開始します。 (request={generation})')
                    count = self._apply(scene, settings)
                    if transition_active:
                        self._keep_transition_on_top(settings)
                    self._log(f'OBS {self._scene_label(scene)}配置へ切り替えました（{count}ソース / {time.monotonic()-started:.2f}秒 / request={generation}）。')
                    _layout_trace(self, 'applied', scene=scene, request=generation, sources=count,
                                  elapsed_ms=round((time.monotonic()-started)*1000, 2))
            except Exception as exc:
                self._log(f'OBSレイアウト切り替え失敗（{time.monotonic()-started:.2f}秒 / request={generation}）: {exc}')
                _layout_trace(self, 'failed', scene=scene, request=generation, error=str(exc))

    def _keep_transition_on_top(self, settings):
        with _layout_io_lock:
            if self._obs_client is None or not _active_transitions:
                return
            name = str(settings.obs_transition_source_name).strip()
            scene = str(settings.obs_layout_scene_name).strip()
            if not name or not scene:
                return
            records = _ordered_records(self._obs_client, scene)
            matches = [r for r in records if r['sourceName'] == name]
            if len(matches) != 1:
                raise ValueError(f'トランジション「{name}」を一意に識別できません。')
            item_id = matches[0]['sceneItemId']
            before = [r['sceneItemId'] for r in records]
            after = [i for i in before if i != item_id] + [item_id]
            if before == after:
                return
            connection = obs_connection(settings)
            key = _scene_key(connection, scene)
            previous = _overlay_orders.get(key)
            restore = previous[2] if previous and before == previous[3] else before
            _overlay_orders[key] = (dict(connection), scene, restore, after, self._log)
            # OBS uses bottom=0, top=item_count-1.
            self._obs_client.set_scene_item_index(scene, item_id, len(records) - 1)



    def _disconnect_client(self) -> None:
        client, self._obs_client = self._obs_client, None
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass

    def _apply(self, scene: str, settings: AppSettings) -> int:
        layout = (
            settings.obs_between_game_layout
            if scene == "between_game"
            else settings.obs_in_game_layout
        )
        label = self._scene_label(scene)
        if not layout:
            raise ValueError(f"OBS {label}レイアウトがまだ保存されていません。")
        last_error = None
        for attempt in range(2):
            try:
                if self._obs_client is None:
                    self._obs_client = _client(obs_connection(settings))
                return apply_scene_layout(
                    obs_connection(settings),
                    settings.obs_layout_scene_name,
                    layout_sources(settings),
                    layout,
                    client=self._obs_client,
                )
            except Exception as exc:
                last_error = exc
                self._disconnect_client()
                if attempt == 0:
                    self._log("OBS接続を再作成してレイアウト切り替えを再試行します。")
        raise last_error or RuntimeError("OBSレイアウト切り替えに失敗しました。")
