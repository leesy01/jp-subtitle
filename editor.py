"""자막 고치기 창 · 용어집 창.
고친 줄은 자막 파일에 바로 반영하고, 번역 기억(engine.memory)에 남겨 다음 번역 때 똑같은 줄은 고친 대로 쓴다.
용어집에 정한 표기는 그 일본어가 나오면 꼭 그 표기로 번역한다."""
import threading
import tkinter as tk

import customtkinter as ctk

import engine

PAGE = 30


def fmt_t(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec // 60 % 60:02}:{sec % 60:02}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02}"


class _Win:
    def _make(self, parent, C, font, title, size):
        self.C, self.font = C, font
        w = self.win = ctk.CTkToplevel(parent, fg_color=C["bg"])
        w.title(title)
        w.geometry(size)
        w.minsize(560, 420)
        w.after(150, lambda: (w.lift(), w.focus_force()))
        return w

    def f(self, size, bold=False):
        return ctk.CTkFont(self.font, size, "bold" if bold else "normal")

    def exists(self):
        try:
            return self.win.winfo_exists()
        except Exception:
            return False


class EditorWindow(_Win):
    """lines: engine.Line 목록 (ko 를 고침). on_save(lines): 파일에 쓰기."""

    def __init__(self, parent, C, font, title, lines, on_save, open_glossary):
        self.lines, self.on_save = lines, on_save
        self.edits = {}                 # 줄 번호 → 고친 한국어 (저장 전)
        self.tried = {}                 # 줄 번호 → [다시] 로 이미 받아 본 번역 (같은 걸 또 내지 않게)
        self.page = 0
        self.view = list(range(len(lines)))
        w = self._make(parent, C, font, "자막 고치기", "860x700")
        f = self.f

        top = ctk.CTkFrame(w, fg_color="transparent")
        top.pack(fill="x", padx=16, pady=(14, 4))
        ctk.CTkLabel(top, text="자막 고치기", font=f(17, True), text_color=C["fg"]).pack(side="left")
        ctk.CTkLabel(top, text="  " + (title[:40] + "…" if len(title) > 40 else title), font=f(12),
                     text_color=C["sub"]).pack(side="left", pady=(4, 0))
        ctk.CTkButton(top, text="📖 용어집", width=84, height=30, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=open_glossary).pack(side="right")
        ctk.CTkLabel(w, text="이상한 번역을 고쳐 [저장]을 누르면 자막에 바로 반영되고, 다음 번역부터 똑같은 줄은 고친 대로 옮겨요.\n"
                            "[다시] 를 누르면 그 줄을 다르게 번역해 봐요 (여러 번 눌러도 돼요). "
                            "이름 표기는 [용어집]에 정하면 이 창에서 그 이름이 나온 줄을 바로 다시 번역해요.",
                     font=f(11), text_color=C["sub"], justify="left", anchor="w").pack(fill="x", padx=18)

        srow = ctk.CTkFrame(w, fg_color="transparent")
        srow.pack(fill="x", padx=16, pady=(8, 4))
        self.q = ctk.CTkEntry(srow, height=32, font=f(12), fg_color=C["card"], border_color=C["line"],
                              placeholder_text="찾기 (일본어나 한국어)")
        self.q.pack(side="left", fill="x", expand=True)
        self.q.bind("<KeyRelease>", lambda e: self._search())
        self.nav = ctk.CTkFrame(srow, fg_color="transparent")
        self.nav.pack(side="right", padx=(8, 0))
        bk = dict(width=36, height=32, font=f(12), fg_color=C["btn"], hover_color=C["btn_h"])
        ctk.CTkButton(self.nav, text="◀", command=lambda: self._go(-1), **bk).pack(side="left")
        self.page_lbl = ctk.CTkLabel(self.nav, text="", font=f(11), text_color=C["sub"], width=70)
        self.page_lbl.pack(side="left")
        ctk.CTkButton(self.nav, text="▶", command=lambda: self._go(1), **bk).pack(side="left")

        self.body = ctk.CTkScrollableFrame(w, fg_color=C["card"], corner_radius=12)
        self.body.pack(fill="both", expand=True, padx=16, pady=6)
        self.body.grid_columnconfigure(1, weight=4, uniform="t")
        self.body.grid_columnconfigure(2, weight=5, uniform="t")

        bot = ctk.CTkFrame(w, fg_color="transparent")
        bot.pack(fill="x", padx=16, pady=(4, 14))
        self.status = ctk.CTkLabel(bot, text="", font=f(12), text_color=C["sub"], anchor="w")
        self.status.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(bot, text="저장", width=100, height=36, font=f(13, True), fg_color=C["accent"],
                      hover_color=C["accent_h"], command=self.save).pack(side="right")
        ctk.CTkButton(bot, text="닫기", width=70, height=36, font=f(12), fg_color=C["btn"],
                      hover_color=C["btn_h"], command=self.close).pack(side="right", padx=8)
        w.protocol("WM_DELETE_WINDOW", self.close)
        self.entries = {}
        self._show()

    def _search(self):
        self._collect()
        s = self.q.get().strip()
        self.view = [i for i, l in enumerate(self.lines)
                     if not s or s in l.ja or s in self.edits.get(i, l.ko or "")]
        self.page = 0
        self._show()

    def _go(self, d):
        self._collect()
        last = max(0, (len(self.view) - 1) // PAGE)
        self.page = min(last, max(0, self.page + d))
        self._show()

    def _collect(self):
        for i, e in self.entries.items():
            v = e.get().strip()
            if v != (self.lines[i].ko or "").strip():
                self.edits[i] = v
            else:
                self.edits.pop(i, None)

    def _show(self):
        C, f = self.C, self.f
        for c in self.body.winfo_children():
            c.destroy()
        self.entries = {}
        pages = max(1, (len(self.view) + PAGE - 1) // PAGE)
        self.page_lbl.configure(text=f"{self.page + 1} / {pages}")
        if not self.view:
            ctk.CTkLabel(self.body, text="찾는 줄이 없어요.", font=f(12), text_color=C["sub"]).grid(row=0, column=0, pady=20)
            return
        for r, i in enumerate(self.view[self.page * PAGE:(self.page + 1) * PAGE]):
            l = self.lines[i]
            ctk.CTkLabel(self.body, text=fmt_t(l.start), font=f(11), text_color=C["sub"], width=54,
                         anchor="nw").grid(row=r, column=0, sticky="nw", padx=(6, 4), pady=4)
            ctk.CTkLabel(self.body, text=l.ja, font=f(12), text_color=C["fg"], anchor="w", justify="left",
                         wraplength=300).grid(row=r, column=1, sticky="ew", padx=4, pady=4)
            e = tk.Entry(self.body, font=(self.font, 11), bg=C["bg"], fg=C["fg"], insertbackground=C["fg"],
                         relief="flat", highlightthickness=1, highlightbackground=C["line"],
                         highlightcolor=C["accent"])
            e.insert(0, self.edits.get(i, l.ko or ""))
            if i in self.edits:
                e.configure(highlightbackground=C["warn"])
            e.grid(row=r, column=2, sticky="ew", padx=(4, 2), pady=4, ipady=5)
            b = ctk.CTkButton(self.body, text="다시", width=40, height=28, font=f(11), fg_color=C["btn"],
                              hover_color=C["btn_h"])
            b.configure(command=lambda i=i, e=e, b=b: self._retranslate(i, e, b))
            b.grid(row=r, column=3, sticky="n", padx=(0, 6), pady=4)
            e.bind("<KeyRelease>", lambda ev, e=e, i=i: e.configure(
                highlightbackground=self.C["warn"] if e.get().strip() != (self.lines[i].ko or "").strip()
                else self.C["line"]))
            self.entries[i] = e
        try:
            self.body._parent_canvas.yview_moveto(0)
        except Exception:
            pass

    def apply_term(self, ja, ko):
        """용어집에 정한 이름이 나온 줄을 새 표기로 다시 번역해 칸에 넣는다 (저장은 [저장]). 다시 번역할 줄 수를 돌려준다."""
        import local_mt
        if not self.exists() or not local_mt.installed():
            return 0
        self._collect()
        idx = [i for i, l in enumerate(self.lines) if ja in l.ja]
        if not idx:
            return 0
        self.status.configure(text=f"「{ja}」 → {ko}: 이 이름이 나온 {len(idx)}줄을 다시 번역하는 중…",
                              text_color=self.C["sub"])

        def run():
            tmp = [engine.Line(self.lines[i].start, self.lines[i].end, self.lines[i].ja, "") for i in idx]
            try:
                local_mt.LocalTranslator().translate(tmp)
                err = ""
            except Exception as ex:     # noqa: BLE001
                err = str(ex)

            def done():
                if not self.exists():
                    return
                if err:
                    self.status.configure(text=f"다시 번역하지 못했어요. {err}", text_color=self.C["bad"])
                    return
                self._collect()
                changed = 0
                for i, t in zip(idx, tmp):
                    new = (t.ko or "").strip()
                    if new and new != self.edits.get(i, self.lines[i].ko or "").strip():
                        self.edits[i] = new
                        changed += 1
                self.q.delete(0, "end")
                self.q.insert(0, ja)            # 바뀐 줄을 바로 보이게 그 이름으로 찾아 둠
                self.view = [i for i, l in enumerate(self.lines) if ja in l.ja]
                self.page = 0
                self._show()
                self.status.configure(text=f"✔ 「{ja}」 → {ko}: {changed}줄을 새 표기로 다시 번역했어요 (노란 테두리). "
                                           "확인하고 [저장]을 눌러 주세요.", text_color=self.C["ok"])
            self.win.after(0, done)
        threading.Thread(target=run, daemon=True).start()
        return len(idx)

    def _retranslate(self, i, e, b):
        """[다시]: 그 줄을 다시 번역해 칸에 넣는다 (저장은 [저장] 을 눌러야). 번역 프로그램이 꺼져 있으면 처음엔 10~30초."""
        import local_mt
        if not local_mt.installed():
            self.status.configure(text="번역 모델이 아직 없어요. ⚙ 설정 → [미리 받기] 를 먼저 눌러 주세요.",
                                  text_color=self.C["warn"])
            return
        l = self.lines[i]
        avoid = {e.get().strip(), (l.ko or "").strip()} | self.tried.setdefault(i, set())
        b.configure(state="disabled", text="…")
        warm = local_mt.running()
        self.status.configure(text="다시 번역하는 중…" + ("" if warm else " (번역 모델을 불러오는 중이라 10~30초)"),
                              text_color=self.C["sub"])

        def run():
            try:
                out, err = local_mt.LocalTranslator().retranslate(l.ja, avoid), ""
            except Exception as ex:     # noqa: BLE001
                out, err = "", str(ex)

            def done():
                if not self.exists():
                    return
                if b.winfo_exists():
                    b.configure(state="normal", text="다시")
                if err or not out:
                    self.status.configure(text=f"다시 번역하지 못했어요. {err}", text_color=self.C["bad"])
                    return
                self.tried[i].add(out)
                if e.winfo_exists():
                    e.delete(0, "end")
                    e.insert(0, out)
                    e.configure(highlightbackground=self.C["warn"] if out != (l.ko or "").strip() else self.C["line"])
                else:                       # 그새 다른 쪽으로 넘겼으면 고친 줄로만 기억
                    self.edits[i] = out
                self.status.configure(text="다시 번역했어요. 마음에 들면 [저장], 아니면 [다시] 를 한 번 더.",
                                      text_color=self.C["ok"])
            self.win.after(0, done)
        threading.Thread(target=run, daemon=True).start()

    def save(self):
        self._collect()
        if not self.edits:
            self.status.configure(text="고친 줄이 없어요.", text_color=self.C["sub"])
            return
        mem = engine.memory()
        for i, ko in self.edits.items():
            l = self.lines[i]
            if mem is not None and ko:
                mem.add_fix(l.ja, l.ko or "", ko)
            l.ko = ko
        n = len(self.edits)
        try:
            self.on_save(self.lines)
        except Exception as e:      # noqa: BLE001
            self.status.configure(text=f"저장하지 못했어요: {e}", text_color=self.C["bad"])
            return
        self.edits = {}
        self._show()
        self.status.configure(text=f"✔ {n}줄 고쳤어요. 똑같은 줄은 다음 번역부터 이렇게 옮겨요.", text_color=self.C["ok"])

    def close(self):
        self._collect()
        if self.edits and not getattr(self, "_warned", False):
            self._warned = True
            self.status.configure(text="저장하지 않은 줄이 있어요. 그래도 닫으려면 [닫기]를 한 번 더 누르세요.",
                                  text_color=self.C["warn"])
            return
        self.win.destroy()


class GlossaryWindow(_Win):
    """용어집: 사용자가 정한 표기 + 예전 번역에서 모은 표기. 고치면 사용자가 정한 표기가 된다."""

    def __init__(self, parent, C, font, on_term=None):
        """on_term(ja, ko): 표기를 정하면 불림 (열려 있는 고치기 창이 그 이름이 나온 줄을 다시 번역)."""
        self.on_term = on_term
        w = self._make(parent, C, font, "용어집", "640x640")
        f = self.f
        self.mem = engine.memory()
        self.page = 0
        top = ctk.CTkFrame(w, fg_color="transparent")
        top.pack(fill="x", padx=16, pady=(14, 2))
        ctk.CTkLabel(top, text="📖 용어집", font=f(17, True), text_color=C["fg"]).pack(side="left")
        self.count = ctk.CTkLabel(top, text="", font=f(11), text_color=C["sub"])
        self.count.pack(side="left", padx=8, pady=(4, 0))
        ctk.CTkLabel(w, text="이름·작품 이름을 어떻게 옮길지 정해 두면, 그 말이 나올 때 그 표기로 번역해요.\n"
                            "회색은 예전에 자동으로 모은 표기, 파란색은 직접 정한 표기예요. 지우려면 한국어를 비우고 Enter.",
                     font=f(11), text_color=C["sub"], justify="left", anchor="w").pack(fill="x", padx=18)
        add = ctk.CTkFrame(w, fg_color=C["card"], corner_radius=10)
        add.pack(fill="x", padx=16, pady=(8, 4))
        ek = dict(height=32, font=f(12), fg_color=C["bg"], border_color=C["line"])
        self.new_ja = ctk.CTkEntry(add, placeholder_text="일본어 (예: ほしこ)", **ek)
        self.new_ja.pack(side="left", fill="x", expand=True, padx=(10, 4), pady=10)
        self.new_ko = ctk.CTkEntry(add, placeholder_text="한국어 (예: 호시코)", **ek)
        self.new_ko.pack(side="left", fill="x", expand=True, padx=4, pady=10)
        self.new_ko.bind("<Return>", lambda e: self.add())
        ctk.CTkButton(add, text="추가", width=60, height=32, font=f(12, True), fg_color=C["accent"],
                      hover_color=C["accent_h"], command=self.add).pack(side="left", padx=(4, 10))
        srow = ctk.CTkFrame(w, fg_color="transparent")
        srow.pack(fill="x", padx=16, pady=(4, 2))
        self.q = ctk.CTkEntry(srow, height=30, font=f(12), fg_color=C["card"], border_color=C["line"],
                              placeholder_text="찾기")
        self.q.pack(side="left", fill="x", expand=True)
        self.q.bind("<KeyRelease>", lambda e: (setattr(self, "page", 0), self.show()))
        bk = dict(width=34, height=30, font=f(12), fg_color=C["btn"], hover_color=C["btn_h"])
        ctk.CTkButton(srow, text="◀", command=lambda: self.go(-1), **bk).pack(side="left", padx=(8, 0))
        self.page_lbl = ctk.CTkLabel(srow, text="", font=f(11), text_color=C["sub"], width=60)
        self.page_lbl.pack(side="left")
        ctk.CTkButton(srow, text="▶", command=lambda: self.go(1), **bk).pack(side="left")
        self.body = ctk.CTkScrollableFrame(w, fg_color=C["card"], corner_radius=12)
        self.body.pack(fill="both", expand=True, padx=16, pady=(6, 8))
        self.body.grid_columnconfigure((0, 1), weight=1)
        self.status = ctk.CTkLabel(w, text="", font=f(11), text_color=C["sub"], anchor="w")
        self.status.pack(fill="x", padx=18, pady=(0, 10))
        self.show()

    def items(self):
        if self.mem is None:
            return []
        s = self.q.get().strip()
        it = [(ja, t) for ja, t in self.mem.terms.items() if not s or s in ja or s in t["ko"]]
        it.sort(key=lambda kv: (not kv[1].get("user"), -kv[1].get("n", 0), -kv[1].get("at", 0)))
        return it

    def go(self, d):
        last = max(0, (len(self.items()) - 1) // 40)
        self.page = min(last, max(0, self.page + d))
        self.show()

    def show(self):
        C, f = self.C, self.f
        for c in self.body.winfo_children():
            c.destroy()
        it = self.items()
        user = sum(1 for t in (self.mem.terms.values() if self.mem else []) if t.get("user"))
        self.count.configure(text=f"직접 정한 {user}개 · 배운 {len(self.mem.terms) - user if self.mem else 0}개")
        pages = max(1, (len(it) + 39) // 40)
        self.page_lbl.configure(text=f"{self.page + 1}/{pages}")
        if not it:
            ctk.CTkLabel(self.body, text="아직 없어요. 자막을 만들면 이름 표기를 자동으로 배워요.", font=f(12),
                         text_color=C["sub"]).grid(row=0, column=0, columnspan=2, pady=20)
            return
        for r, (ja, t) in enumerate(it[self.page * 40:(self.page + 1) * 40]):
            ctk.CTkLabel(self.body, text=ja, font=f(12), text_color=C["fg"], anchor="w").grid(
                row=r, column=0, sticky="ew", padx=(8, 4), pady=3)
            e = tk.Entry(self.body, font=(self.font, 11), bg=C["bg"],
                         fg=C["accent"] if t.get("user") else C["sub"], insertbackground=C["fg"], relief="flat",
                         highlightthickness=1, highlightbackground=C["line"], highlightcolor=C["accent"])
            e.insert(0, t["ko"])
            e.grid(row=r, column=1, sticky="ew", padx=(4, 8), pady=3, ipady=4)
            e.bind("<Return>", lambda ev, ja=ja, e=e: self.set(ja, e.get()))

    def set(self, ja, ko):
        self.mem.set_term(ja, ko)
        self.status.configure(text=f"✔ {ja} → {ko.strip()} 로 정했어요." if ko.strip() else f"✔ {ja} 를 지웠어요.",
                              text_color=self.C["ok"])
        self.show()
        if ko.strip() and self.on_term:
            n = self.on_term(ja.strip(), ko.strip())
            if n:
                self.status.configure(text=f"✔ {ja} → {ko.strip()} 로 정했어요. 고치기 창에서 이 이름이 나온 {n}줄을 "
                                           "다시 번역하고 있어요.", text_color=self.C["ok"])

    def add(self):
        ja, ko = self.new_ja.get().strip(), self.new_ko.get().strip()
        if not ja or not ko:
            self.status.configure(text="일본어와 한국어를 둘 다 넣어 주세요.", text_color=self.C["warn"])
            return
        self.new_ja.delete(0, "end")
        self.new_ko.delete(0, "end")
        self.q.delete(0, "end")
        self.win.focus_set()            # 칸 안내 글씨가 다시 보이게
        self.page = 0
        self.set(ja, ko)
