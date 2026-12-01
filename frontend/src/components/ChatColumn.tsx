import { type ReactNode, type Ref, useState } from "react";
import type { IconName } from "../ui/Icon";
import { PinnableColumn } from "../ui/PinnableColumn";
import { PinnablePanel, type PinnablePanelHandle } from "../ui/PinnablePanel";
import { usePanelSize } from "../ui/usePanelSize";
import styles from "./ChatColumn.module.css";
import { ChatPane, type ChatPaneProps } from "./ChatPane";
import { useChatPinned } from "./chatVisibility";

/** The column's width until its divider is moved, px. */
const WIDTH_PX = 320;

/** A pinned panel's header row (PinnablePanel.module.css: min-height var(--space-32)). */
const PANEL_HEADER_PX = 32;

/** One pinnable panel's state, from `usePinned` (or `useChatDock` for the chat). */
export interface PanelPin {
  pinned: boolean;
  onPinnedChange(pinned: boolean): void;
  /** To open its peek from outside, such as a shortcut while it is unpinned. */
  handle?: Ref<PinnablePanelHandle>;
}

/** Where the chat is docked: its pin and the column's width, one choice for every page. */
export interface ChatDock {
  pin: PanelPin;
  width: number;
  onWidthChange(px: number): void;
}

/** True on a phone-sized screen. */
export function startsNarrow(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(max-width: 40rem)").matches;
}

/** The remembered chat dock, shared by every page with a chat. */
export function useChatDock(handle?: PanelPin["handle"]): ChatDock {
  const [narrow] = useState(startsNarrow);
  const [pinned, onPinnedChange] = useChatPinned(!narrow);
  const [width, onWidthChange] = usePanelSize("inspector", WIDTH_PX);
  return { pin: { pinned, onPinnedChange, handle }, width, onWidthChange };
}

/** The chat's region: ChatPane filling it. The only place a ChatPane is mounted. */
export function ChatRegion(props: ChatPaneProps) {
  return (
    <section aria-label="Chat" className={styles.region}>
      <ChatPane {...props} />
    </section>
  );
}

/** A panel above the chat: the problem's description, a presentation's participants. */
export interface ChatColumnTop extends PanelPin {
  title: string;
  icon: IconName;
  children: ReactNode;
  /** Its smallest height without its header, px. */
  minHeight: number;
}

export interface ChatColumnProps {
  chat: ChatPaneProps;
  pin: PanelPin;
  width?: number;
  onWidthChange?(px: number): void;
  top?: ChatColumnTop;
}

/**
 * The one chat window of the app (constitution-ui B): a flat, square-edged column docked to the
 * right edge at full height, headed by the panel's pill bar, pinnable and resizable, with an
 * optional panel above the chat. Every session page uses it, so the chat looks and behaves the
 * same everywhere; pin and width are shared too (`useChatDock`).
 */
export function ChatColumn({ chat, pin, width, onWidthChange, top }: ChatColumnProps) {
  const size = width === undefined ? undefined : `${width}px`;
  const panel = {
    title: "Chat",
    icon: "chat" as const,
    pinned: pin.pinned,
    onPinnedChange: pin.onPinnedChange,
    children: <ChatRegion {...chat} />,
  };

  if (!top) {
    return (
      <aside aria-label="Inspector" className={styles.single}>
        <PinnablePanel
          ref={pin.handle}
          edge="right"
          size={size}
          onResize={onWidthChange}
          minSize={240}
          keepFree={480}
          resizeLabel="Resize inspector"
          {...panel}
        />
      </aside>
    );
  }
  // The top panel takes the height it needs, so it usually reads without scrolling. The chat
  // keeps its input, and room for a few messages once there are any. Moving the divider takes over.
  return (
    <PinnableColumn
      label="Inspector"
      top={{
        title: top.title,
        icon: top.icon,
        pinned: top.pinned,
        onPinnedChange: top.onPinnedChange,
        handle: top.handle,
        children: top.children,
      }}
      bottom={{ ...panel, handle: pin.handle }}
      split={{
        minTop: top.minHeight + PANEL_HEADER_PX,
        minBottom: 160 + PANEL_HEADER_PX,
        fitTop: (chat.messages.length > 0 ? 280 : 160) + PANEL_HEADER_PX,
        dividerLabel: `Resize ${top.title.toLowerCase()} and chat`,
      }}
      width={size}
      onWidthChange={onWidthChange}
    />
  );
}
