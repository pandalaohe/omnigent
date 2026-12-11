import { useContext, useLayoutEffect, useRef, type RefObject } from "react";
import {
  ConversationScrollLockContext,
  isQuestionCardScrollHeld,
  QUESTION_CARD_SCROLL_CHANGE_EVENT,
} from "@/components/ai-elements/conversation";
import { createTextFieldMirror } from "@/lib/textFieldMirror";

export function useQuestionCardScroll(
  rootRef: RefObject<HTMLDivElement | null>,
  held: boolean,
  field: HTMLTextAreaElement | null,
  navigation?: {
    step: number;
    selection: string | string[] | undefined;
    questionRef: RefObject<HTMLFieldSetElement | null>;
    actionsRef: RefObject<HTMLDivElement | null>;
  },
) {
  const lock = useContext(ConversationScrollLockContext);
  const hold = lock?.holdQuestionCard;
  useLayoutEffect(() => {
    const root = rootRef.current;
    if (!held || !root?.closest(".session-chat-transcript")) return undefined;
    return hold?.(root);
  }, [held, hold, rootRef]);

  const { step, selection, questionRef, actionsRef } = navigation ?? {};
  const previous = useRef({ step, selection });
  useLayoutEffect(() => {
    const stepped = step !== previous.current.step;
    const picked = selection !== previous.current.selection;
    previous.current = { step, selection };
    if ((!stepped && !picked) || step === undefined) return;
    const question = questionRef?.current;
    const scroller = question?.closest("[role='log']")?.firstElementChild;
    if (!question || !(scroller instanceof HTMLElement) || !scroller.contains(question)) return;
    const scrollRect = scroller.getBoundingClientRect();
    const composer = scroller
      .closest("[data-chat-surface]")
      ?.querySelector<HTMLElement>(".chat-composer-form");
    const composerTop = composer?.getBoundingClientRect().top ?? scrollRect.bottom;
    const headerInset = parseFloat(getComputedStyle(question).scrollMarginTop) || 0;
    const top = scrollRect.top + headerInset + 8;
    const bottom = Math.min(scrollRect.bottom - 32, composerTop - 8);
    const height = bottom - top;
    if (height <= 0) return;

    let bounds = question.getBoundingClientRect();
    const actionsBottom = actionsRef?.current?.getBoundingClientRect().bottom ?? bounds.bottom;
    // A selection can push the navigation below the composer by adding a preview.
    // The question heading can stay clipped while the user is answering it.
    if (!stepped && actionsBottom <= bottom) return;
    if (!stepped || actionsBottom - bounds.top > height) {
      // Preserve the active answer and navigation together when the entire fieldset cannot fit.
      const selected = Array.isArray(selection) ? selection.at(-1) : selection;
      const selectedInput = Array.from(
        question.querySelectorAll<HTMLInputElement>("input:checked"),
      ).find((input) => input.value === selected);
      const row =
        selectedInput?.closest("label") ??
        question.querySelector("input:focus")?.closest("label") ??
        question.querySelector('[data-highlighted="true"]') ??
        question.querySelector("label");
      const rowBounds = row?.getBoundingClientRect();
      if (
        rowBounds &&
        (!stepped || bounds.height > height || actionsBottom - rowBounds.top <= height)
      ) {
        bounds = rowBounds;
      }
    }
    const end = actionsBottom - bounds.top <= height ? actionsBottom : bounds.bottom;
    const delta =
      bounds.top < top || end - bounds.top > height ? bounds.top - top : Math.max(0, end - bottom);
    if (Math.abs(delta) < 1) return;
    if (delta < 0 && !isQuestionCardScrollHeld(scroller)) lock?.stopScroll();
    scroller.scrollTop += delta;
  }, [actionsRef, lock, questionRef, selection, step]);

  useLayoutEffect(() => {
    const log = field?.closest<HTMLElement>("[role='log']");
    const scroller = log?.firstElementChild;
    if (!held || !field || !(scroller instanceof HTMLElement) || !log) return;
    const composer = scroller
      .closest("[data-chat-surface]")
      ?.querySelector<HTMLElement>(".chat-composer-form");
    const viewport = window.visualViewport;
    let frame = 0;
    let keyboardRoom = 0;
    // Reuse the attached mirror throughout focus. Attaching one on every input
    // forces document-wide style invalidation in WebKit (see upstream #14492).
    const host = document.createElement("div");
    host.setAttribute("aria-hidden", "true");
    host.style.cssText =
      "position:fixed;inset:0 auto auto 0;width:0;height:0;overflow:hidden;contain:strict";
    // Let CSS resolve the safe-area calculation used by the transcript mask.
    host.style.paddingTop = "var(--chat-header-fade-end, 0px)";
    scroller.append(host);
    const prefix = document.createTextNode("");
    const tail = document.createElement("span");
    let mirror: HTMLDivElement | undefined;

    const reveal = () => {
      frame = 0;
      if (document.activeElement !== field || !isQuestionCardScrollHeld(scroller)) return;
      const scrollRect = scroller.getBoundingClientRect();
      const composerTop = composer?.getBoundingClientRect().top ?? scrollRect.bottom;
      const layoutBottom = Math.min(scrollRect.bottom, composerTop);
      const viewportTop = viewport?.offsetTop ?? 0;
      const viewportBottom = viewport ? viewportTop + viewport.height : window.innerHeight;
      const room = Math.ceil(Math.max(0, layoutBottom - viewportBottom));
      if (room !== keyboardRoom) {
        keyboardRoom = room;
        scroller.style.setProperty("--question-card-keyboard-room", `${room}px`);
      }
      const top = Math.max(scrollRect.top + host.getBoundingClientRect().height, viewportTop) + 8;
      // Desktop fades the last 32px of the transcript. On a phone the fade
      // starts 8px above the composer, whose stack overlays the scroller.
      const fade = composerTop < scrollRect.bottom ? 8 : 32;
      const bottom = Math.min(layoutBottom - fade, viewportBottom - 8);
      if (bottom <= top) return;
      const fieldRect = field.getBoundingClientRect();
      if (fieldRect.top >= top && fieldRect.bottom <= bottom) return;
      if (fieldRect.width === 0) return;

      const style = getComputedStyle(field);
      const nextMirror = createTextFieldMirror(field, style);
      if (mirror?.style.cssText !== nextMirror.style.cssText) {
        nextMirror.append(prefix, tail);
        host.replaceChildren(nextMirror);
        mirror = nextMirror;
      }
      if (!mirror) return;
      const offset =
        field.selectionDirection === "backward" ? field.selectionStart : field.selectionEnd;
      prefix.data = field.value.slice(0, offset);
      tail.textContent = field.value.slice(offset) || " ";
      const glyph = tail.getClientRects()[0];
      if (!glyph) return;
      const lineHeight = parseFloat(style.lineHeight) || glyph.height;
      if (lineHeight <= 0) return;
      const line = Math.floor(
        (glyph.top + glyph.height / 2 - mirror.getBoundingClientRect().top) / lineHeight,
      );
      const lineTop =
        fieldRect.top +
        field.clientTop +
        (parseFloat(style.paddingTop) || 0) +
        line * lineHeight -
        field.scrollTop;
      const delta = Math.max(lineTop + lineHeight - bottom, 0) + Math.min(lineTop - top, 0);
      if (Math.abs(delta) >= 1) scroller.scrollTop += delta;
    };
    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(reveal);
    };
    scroller.addEventListener(QUESTION_CARD_SCROLL_CHANGE_EVENT, schedule);
    field.addEventListener("input", schedule);
    field.addEventListener("keyup", schedule);
    field.addEventListener("select", schedule);
    document.addEventListener("selectionchange", schedule);
    viewport?.addEventListener("resize", schedule);
    viewport?.addEventListener("scroll", schedule);
    const observer = new ResizeObserver(schedule);
    observer.observe(field);
    observer.observe(scroller);
    if (composer) observer.observe(composer);
    schedule();
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      scroller.removeEventListener(QUESTION_CARD_SCROLL_CHANGE_EVENT, schedule);
      field.removeEventListener("input", schedule);
      field.removeEventListener("keyup", schedule);
      field.removeEventListener("select", schedule);
      document.removeEventListener("selectionchange", schedule);
      viewport?.removeEventListener("resize", schedule);
      viewport?.removeEventListener("scroll", schedule);
      host.remove();
      scroller.style.removeProperty("--question-card-keyboard-room");
    };
  }, [field, held]);
}
