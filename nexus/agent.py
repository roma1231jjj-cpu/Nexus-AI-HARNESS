"""Цикл агента: сообщение → модель → инструменты → результат, с политикой доступа."""

from __future__ import annotations

import queue
import re
import threading
import time
import os
from pathlib import Path
from typing import Any

from . import config, protocol, providers, tools
from .browser import BrowserHub
from .store import Store


def _log(message: str) -> None:
    """Минимальный лог воркера в data/daemon.log: потеря сообщения не должна проходить молча."""
    try:
        config.DATA.mkdir(parents=True, exist_ok=True)
        path = config.DATA / "daemon.log"
        if path.exists() and path.stat().st_size > 1024 * 1024:
            os.replace(path, path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} agent: {message}\n")
    except OSError:
        pass


class SessionBus:
    """События сессии для SSE + ожидание подтверждений."""

    def __init__(self) -> None:
        self._queues: dict[str, list[queue.Queue]] = {}
        self._pending: dict[str, dict[str, threading.Event]] = {}
        self._decisions: dict[str, str] = {}
        self._stops: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def subscribe(self, session_id: str) -> queue.Queue:
        # Ограниченная очередь: отвалившийся/медленный SSE-клиент не должен
        # копить события и съедать память демона.
        q: queue.Queue = queue.Queue(maxsize=1000)
        with self._lock:
            self._queues.setdefault(session_id, []).append(q)
        return q

    def unsubscribe(self, session_id: str, q: queue.Queue) -> None:
        with self._lock:
            items = self._queues.get(session_id, [])
            if q in items:
                items.remove(q)
            if not items:
                self._queues.pop(session_id, None)

    def emit(self, session_id: str, event: dict[str, Any]) -> None:
        event.setdefault("time", protocol.now())
        with self._lock:
            for q in self._queues.get(session_id, []):
                try:
                    q.put_nowait(event)
                except queue.Full:
                    # Теряем самый старый кадр, а не весь поток: UI затем
                    # догонит состояние через resync.
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(event)
                    except queue.Full:
                        pass

    def stop_signal(self, session_id: str) -> threading.Event:
        with self._lock:
            return self._stops.setdefault(session_id, threading.Event())

    def stop(self, session_id: str) -> None:
        self.stop_signal(session_id).set()
        # Не оставляем подтверждение висеть до таймаута: стоп = отказ.
        with self._lock:
            for call_id, flag in (self._pending.get(session_id) or {}).items():
                self._decisions[call_id] = "stopped"
                flag.set()

    def clear_stop(self, session_id: str) -> None:
        self.stop_signal(session_id).clear()

    def forget(self, session_id: str) -> None:
        """Ход закончился/сессию удалили: не копим Event на каждую сессию."""
        with self._lock:
            self._stops.pop(session_id, None)
            self._pending.pop(session_id, None)

    def _drop_pending(self, session_id: str, call_id: str) -> None:
        pending = self._pending.get(session_id)
        if pending is not None:
            pending.pop(call_id, None)
            if not pending:
                self._pending.pop(session_id, None)

    def ask(self, session_id: str, call_id: str) -> str:
        flag = threading.Event()
        with self._lock:
            self._pending.setdefault(session_id, {})[call_id] = flag
        deadline = time.time() + 900
        while time.time() < deadline:
            if flag.wait(timeout=0.25):
                with self._lock:
                    self._drop_pending(session_id, call_id)
                    return self._decisions.pop(call_id, "deny")
            if self.stop_signal(session_id).is_set():
                with self._lock:
                    self._drop_pending(session_id, call_id)
                    self._decisions.pop(call_id, None)
                return "stopped"
        with self._lock:
            self._drop_pending(session_id, call_id)
        return "timeout"

    def decide(self, call_id: str, decision: str) -> bool:
        with self._lock:
            for flags in self._pending.values():
                if call_id in flags:
                    self._decisions[call_id] = decision
                    flags[call_id].set()
                    return True
        # Незнакомый call_id не должен копить решения в памяти.
        return False


_STREAM_END = object()
MAX_REPLY_CHARS = 400_000
MAX_CALLS_PER_STEP = 64


def _iter_stoppable(events: Any, stop: threading.Event) -> Any:
    """Читает поток модели в фоне, чтобы «стоп» срабатывал во время генерации."""
    channel: queue.Queue = queue.Queue(maxsize=256)
    cancelled = threading.Event()

    def deliver(item: Any) -> None:
        while not cancelled.is_set():
            try:
                channel.put(item, timeout=0.2)
                return
            except queue.Full:
                continue

    def pump() -> None:
        try:
            for event in events:
                if cancelled.is_set():
                    break
                # Не блокируемся навсегда на полной очереди после Stop:
                # иначе поток-читатель и HTTP-ответ живут до конца генерации.
                deliver(event)
            deliver(_STREAM_END)
        except BaseException as exc:  # noqa: BLE001
            deliver(exc)
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass

    threading.Thread(target=pump, daemon=True, name="nexus-stream").start()
    try:
        while not stop.is_set():
            try:
                item = channel.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is _STREAM_END:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        cancelled.set()


class Runner:
    def __init__(self, store: Store, bus: SessionBus, hub: BrowserHub, hooks: Any = None) -> None:
        self.store = store
        self.bus = bus
        self.hub = hub
        self.hooks = hooks
        self._running: dict[str, bool] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- политика
    @staticmethod
    def needs_approval(cfg: dict[str, Any], tool_name: str, args: dict[str, Any]) -> bool:
        mode = cfg.get("mode", "plan")
        if not config.valid_mode(mode):
            # опечатка/подделка в конфиге не должна тихо включать полный доступ
            mode = "plan"
        tool = tools.TOOLS.get(tool_name) or {}
        if mode == "full":
            # Full снимает рутину, но не необратимые команды: даже здесь
            # удаление диска/аккаунтов должно быть осознанным решением.
            return tool_name == "shell" and tools.is_dangerous(str(args.get("command", "")))
        if mode == "plan":
            return True
        # act: спрашиваем про мышь/клавиатуру, JS в браузере и опасные команды
        if tool.get("class") == "gui":
            return True
        if tool_name == "browser_eval":
            return True
        if tool_name == "shell" and tools.is_dangerous(str(args.get("command", ""))):
            return True
        return False

    # ---------------------------------------------------------------- запуск
    def start_turn(self, session_id: str, text: str, cfg: dict[str, Any]) -> bool:
        with self._lock:
            if self._running.get(session_id):
                return False
            # Сбрасываем прошлый Stop до старта воркера. Если сделать это
            # внутри воркера, Stop, нажатый сразу после POST, терялся.
            self.bus.clear_stop(session_id)
            self._running[session_id] = True
        thread = threading.Thread(target=self._turn_worker, args=(session_id, text, cfg),
                                  name=f"nexus-turn-{session_id[-6:]}", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            with self._lock:
                self._running[session_id] = False
            raise
        return True

    def is_running(self, session_id: str) -> bool:
        return bool(self._running.get(session_id))

    def running_ids(self) -> set[str]:
        """Идентификаторы сессий с живым ходом: prune_empty их не трогает."""
        with self._lock:
            return {sid for sid, on in self._running.items() if on}

    # ---------------------------------------------------------------- воркер
    def _turn_worker(self, session_id: str, text: str, cfg: dict[str, Any]) -> None:
        try:
            session = self.store.get(session_id)
            if session is None:
                # B1: молчаливый return скрывал потерю сообщения (сессию удалили
                # между POST и стартом воркера). Теперь факт — в daemon.log.
                _log(f"ход отменён: сессия {session_id} удалена до старта воркера, "
                     f"сообщение не доставлено ({len(text)} симв.)")
                return
            self.store.title_from(session, text)

            user_msg = protocol.message("user", [protocol.text_part(text)])
            session["messages"].append(user_msg)
            session["mode"] = cfg.get("mode", session.get("mode"))
            self.store.save(session)
            self.bus.emit(session_id, {"type": "message", "message": user_msg})

            ctx = tools.Ctx(Path(cfg.get("workspace") or config.WORKSPACE), self.hub, session,
                            stop=self.bus.stop_signal(session_id))
            try:
                max_steps = int(cfg.get("max_steps", 24))
                if isinstance(cfg.get("max_steps"), bool) or not 1 <= max_steps <= 200:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                max_steps = 24
            if self.hooks:
                self.hooks.fire("session_start", session=session_id)
                self.hooks.fire("before_agent_start", session=session_id, prompt=text)

            for step in range(max_steps):
                if self.bus.stop_signal(session_id).is_set():
                    self.bus.emit(session_id, {"type": "error", "code": "ev.stopped", "vars": {},
                                               "text": "остановлено пользователем"})
                    break

                self.bus.emit(session_id, {"type": "status", "state": "thinking"})
                reply = protocol.message("assistant")
                session["messages"].append(reply)
                buffer: list[str] = []
                buffer_chars = 0
                calls: list[dict[str, Any]] = []
                used_call_ids: set[str] = set()
                stream_error = ""

                try:
                    system_text = config.system_prompt(cfg)
                    # История не должна вылезать за окно модели: бюджет считаем
                    # от num_ctx (конфиг), а не от зашитого лимита.
                    max_chars = protocol.history_max_chars(cfg.get("num_ctx"), len(system_text))
                    chat = [{"role": "system", "content": system_text}]
                    chat += protocol.to_chat(session["messages"][:-1], max_chars=max_chars)
                    for event in _iter_stoppable(
                        providers.stream(cfg, chat, tools.schemas()),
                        self.bus.stop_signal(session_id),
                    ):
                        if not isinstance(event, dict):
                            continue
                        if event.get("type") == "text" and isinstance(event.get("text"), str):
                            buffer_chars += len(event["text"])
                            if buffer_chars > MAX_REPLY_CHARS:
                                raise providers.ProviderError("ответ модели слишком длинный")
                            buffer.append(event["text"])
                            self.bus.emit(session_id, {"type": "delta", "message_id": reply["id"],
                                                       "text": event["text"]})
                        elif event.get("type") == "tool_call":
                            call = event.get("call")
                            if not isinstance(call, dict):
                                continue
                            name = call.get("name")
                            if not isinstance(name, str) or not name.strip():
                                continue
                            call_id = call.get("id")
                            # Дубли id ломают пару tool_call/tool_result в истории.
                            if (not isinstance(call_id, str) or not call_id
                                    or call_id in used_call_ids):
                                call_id = protocol.nid("call_")
                            used_call_ids.add(call_id)
                            args = call.get("args")
                            if args is None:
                                args = {}
                            elif not isinstance(args, dict):
                                # Кривой JSON провайдера: приводим к объекту один раз,
                                # чтобы история и исполнение видели одни и те же аргументы.
                                args = {"raw": args}
                            clean_call = {"id": call_id, "name": name, "args": args}
                            if len(calls) >= MAX_CALLS_PER_STEP:
                                raise providers.ProviderError(
                                    "модель запросила слишком много инструментов за шаг")
                            calls.append(clean_call)
                            part = protocol.tool_call_part(call_id, name, args)
                            if not reply["parts"]:
                                reply["parts"] = ([protocol.text_part("".join(buffer))]
                                                  if buffer else [])
                            # Инкрементально: пересборка [text]+[все tool_call] на
                            # каждый вызов давала O(n²) — при 64 вызовах копий
                            # мегабайты ради неизменного результата.
                            reply["parts"].append(part)
                            self.bus.emit(session_id, {"type": "tool_call", "message_id": reply["id"],
                                                       "part": part})
                        elif event.get("type") == "done":
                            break
                except Exception as exc:  # noqa: BLE001
                    stream_error = f"{type(exc).__name__}: {exc}"

                parts: list[dict[str, Any]] = []
                if buffer:
                    parts.append(protocol.text_part("".join(buffer)))
                if not self.bus.stop_signal(session_id).is_set():
                    parts.extend(
                        protocol.tool_call_part(c["id"], c["name"], c["args"]) for c in calls
                    )
                else:
                    calls = []
                reply["parts"] = parts
                self.store.save(session)

                if stream_error and self.hooks:
                    self.hooks.on_error(session_id, stream_error)
                if stream_error:
                    # Оборванный стрим мог успеть отдать tool_call без результата.
                    # Оставляем только текст: иначе в истории навсегда останется
                    # assistant(tool_call) без парного tool-сообщения.
                    reply["parts"] = [protocol.text_part("".join(buffer))] if buffer else []
                    # ошибку сохраняем в сессию, иначе после перезагрузки страницы от неё не остаётся следа
                    self.bus.emit(session_id, {"type": "error", "text": stream_error})
                    if not reply["parts"]:
                        session["messages"].remove(reply)
                    session["messages"].append(
                        protocol.message("assistant", [protocol.error_part(stream_error)]))
                    self.store.save(session)
                    break

                if self.bus.stop_signal(session_id).is_set():
                    # Stop во время генерации: частичные tool_call уже
                    # отброшены, но пользователь должен увидеть причину.
                    self.bus.emit(session_id, {"type": "error", "code": "ev.stopped",
                                               "vars": {}, "text": "остановлено пользователем"})
                    break

                if not calls:
                    if self.hooks:
                        self.hooks.fire("turn_end", session=session_id, step=step + 1)
                    break

                stopped_at: int | None = None
                for call_index, call in enumerate(calls):
                    if self.bus.stop_signal(session_id).is_set():
                        stopped_at = call_index
                        break
                    name = call["name"]
                    raw_args = call.get("args")
                    if raw_args is None:
                        args = {}
                    elif isinstance(raw_args, dict):
                        args = raw_args
                    else:
                        # Кривой JSON от провайдера не должен ронять весь ход
                        # исключением AttributeError вне try инструмента.
                        args = {"raw": raw_args}

                    if self.needs_approval(cfg, name, args):
                        part = protocol.approval_part(call["id"], name, args)
                        session["messages"].append(protocol.message("tool", [part], {"pending": True}))
                        try:
                            self.store.save(session)
                            self.bus.emit(session_id, {"type": "approval", "call_id": call["id"],
                                                       "tool": name, "input": args})
                            decision = self.bus.ask(session_id, call["id"])
                        finally:
                            # Даже сбой сохранения/ожидания не должен оставлять
                            # tool-сообщение с approval вместо tool_result.
                            if session["messages"] and session["messages"][-1].get("meta", {}).get("pending"):
                                session["messages"].pop()
                        if decision == "stopped":
                            result = protocol.tool_result_part(
                                call["id"], name, "остановлено пользователем", ok=False,
                                meta={"denied": True, "stopped": True},
                                code="ev.stopped", vars={})
                            session["messages"].append(protocol.message("tool", [result]))
                            self.store.save(session)
                            self.bus.emit(session_id, {"type": "tool_result", "part": result})
                            stopped_at = call_index + 1
                            break
                        if decision != "allow":
                            output, ok = f"пользователь отклонил ({decision})", False
                            result = protocol.tool_result_part(
                                call["id"], name, output, ok=False, meta={"denied": True},
                                code="ev.denied", vars={"decision": decision})
                            session["messages"].append(protocol.message("tool", [result]))
                            self.store.save(session)
                            self.bus.emit(session_id, {"type": "tool_result", "part": result})
                            continue

                    if self.hooks:
                        try:
                            allowed, reason = self.hooks.pre_tool(name, args, session_id)
                        except Exception as exc:  # noqa: BLE001
                            # Сбой хука не должен рвать пару tool_call/result.
                            allowed, reason = False, f"{type(exc).__name__}: {exc}"
                        if not allowed:
                            blocked = protocol.tool_result_part(
                                call["id"], name, f"заблокировано хуком: {reason}", ok=False,
                                meta={"hook": True}, code="ev.hookBlocked",
                                vars={"reason": reason})
                            session["messages"].append(protocol.message("tool", [blocked]))
                            self.store.save(session)
                            self.bus.emit(session_id, {"type": "tool_result", "part": blocked})
                            continue

                    if self.bus.stop_signal(session_id).is_set():
                        result = protocol.tool_result_part(
                            call["id"], name, "остановлено пользователем", ok=False,
                            meta={"denied": True, "stopped": True},
                            code="ev.stopped", vars={})
                        session["messages"].append(protocol.message("tool", [result]))
                        self.store.save(session)
                        self.bus.emit(session_id, {"type": "tool_result", "part": result})
                        stopped_at = call_index + 1
                        break

                    self.bus.emit(session_id, {"type": "status", "state": "running", "tool": name})
                    started = time.time()
                    try:
                        output, ok = tools.execute(ctx, name, args)
                    except Exception as exc:  # noqa: BLE001
                        # Пара assistant(tool_call)/tool(result) не должна
                        # разрываться даже при неожиданном сбое диспетчера.
                        output, ok = f"инструмент упал: {type(exc).__name__}: {exc}", False
                    elapsed = int((time.time() - started) * 1000)
                    if self.hooks:
                        try:
                            self.hooks.post_tool(name, args, output, ok, session_id, elapsed)
                        except Exception:  # noqa: BLE001
                            pass
                    meta: dict[str, Any] = {"ms": elapsed}
                    shot = re.search(r"([A-Za-z]:\\[^\n]+\.(?:png|jpe?g))", output, re.IGNORECASE)
                    if shot and name in ("screen_shot", "browser_screenshot"):
                        meta["image"] = shot.group(1)
                    result = protocol.tool_result_part(call["id"], name, output, ok=ok,
                                                       meta=meta)
                    session["messages"].append(protocol.message("tool", [result]))
                    self.store.save(session)
                    self.bus.emit(session_id, {"type": "tool_result", "part": result})
                    if session.get("todos"):
                        self.bus.emit(session_id, {"type": "todos", "todos": session["todos"]})

                if stopped_at is not None:
                    # Останавливаться между параллельными вызовами можно, но
                    # каждый assistant(tool_call) обязан получить tool-результат.
                    for call in calls[stopped_at:]:
                        result = protocol.tool_result_part(
                            call["id"], call["name"], "остановлено пользователем", ok=False,
                            meta={"denied": True, "stopped": True},
                            code="ev.stopped", vars={})
                        session["messages"].append(protocol.message("tool", [result]))
                        self.store.save(session)
                        self.bus.emit(session_id, {"type": "tool_result", "part": result})
                    self.bus.emit(session_id, {"type": "error", "code": "ev.stopped",
                                               "vars": {}, "text": "остановлено пользователем"})

                if self.hooks:
                    self.hooks.fire("turn_end", session=session_id, step=step + 1)
                if self.bus.stop_signal(session_id).is_set():
                    break
            else:
                self.bus.emit(session_id, {"type": "error", "code": "ev.stepLimit",
                                           "vars": {"max_steps": max_steps},
                                           "text": f"лимит шагов ({max_steps}) — задача приостановлена"})

            self.store.save(session)
        except Exception as exc:  # noqa: BLE001
            # Не оставляем сбой только в SSE: после перезагрузки страницы
            # пользователь должен видеть, что оборот упал.
            try:
                current = locals().get("session")
                if isinstance(current, dict):
                    current["messages"].append(protocol.message(
                        "assistant", [protocol.error_part(f"сбой оборота: {exc}")]))
                    self.store.save(current)
            except Exception:  # noqa: BLE001
                pass
            self.bus.emit(session_id, {"type": "error", "code": "ev.turnFailed",
                                       "vars": {"e": str(exc)},
                                       "text": f"сбой оборота: {exc}"})
        finally:
            if self.hooks:
                try:
                    self.hooks.fire("agent_end", session=session_id)
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                self._running.pop(session_id, None)
            self.bus.forget(session_id)
            self.bus.emit(session_id, {"type": "status", "state": "idle"})
            self.bus.emit(session_id, {"type": "done"})
