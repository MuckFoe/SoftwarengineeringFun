import type { ReactNode } from "react";
import { SplitPane } from "../ui/SplitPane";
import { ChatColumn, ChatRegion, type PanelPin } from "./ChatColumn";
import type { ChatPaneProps } from "./ChatPane";
import { DescriptionPane } from "./DescriptionPane";
import styles from "./SessionInspector.module.css";

export type { ChatPaneProps, PanelPin };

/** The description's smallest height, px. */
const DESCRIPTION_MIN_PX = 120;

export interface SessionInspectorProps {
  /** Sanitised description HTML; undefined while unknown → the Chat region fills the area alone. */
  descriptionHtml?: string;
  chatVisible: boolean;
  /** Passed through to ChatPane (readOnly true in a stale session). */
  chat: ChatPaneProps;
  /** Model hints for the current problem (spec 020), below the description in its section. */
  hints?: ReactNode;
  /**
   * Pinnable panels instead of the collapsible chat: the description (with hints) and the chat
   * are each pinned or a strip that peeks on hover or focus (`PinnableColumn`). Given, it
   * renders its own Inspector landmark (do not wrap it in `Inspector`), and `chatVisible`
   * only tells the chat whether it is on screen.
   */
  pins?: { description: PanelPin; chat: PanelPin };
  /**
   * With pins: the column's width in px, and where its left-edge divider reports a new one.
   * Both pinned panels share the width.
   */
  width?: number;
  onWidthChange?(px: number): void;
}

/**
 * The session's side area (spec 008 FR-1, FR-2, FR-8, FR-9): the description above the
 * chat, each its own region, split by a resizable divider. A hidden chat stays mounted,
 * collapsed, aria-hidden and inert, and the description fills the area. Model hints sit
 * below the description, beside the current problem (spec 020 FR-1).
 */
export function SessionInspector({
  descriptionHtml,
  chatVisible,
  chat,
  hints,
  pins,
  width,
  onWidthChange,
}: SessionInspectorProps) {
  const shownChat = { ...chat, visible: chatVisible };
  const descriptionRegion = (
    <section
      aria-label="Description"
      // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrollable region must be reachable by keyboard.
      tabIndex={0}
      className={styles.description}
      data-fit-content=""
    >
      {descriptionHtml !== undefined && <DescriptionPane html={descriptionHtml} />}
      {hints}
    </section>
  );
  // Hints already given stay visible even when the description can't be loaded (spec 020 FR-15).
  const chatOnly = descriptionHtml === undefined && !hints;

  if (pins) {
    return (
      <ChatColumn
        chat={shownChat}
        pin={pins.chat}
        width={width}
        onWidthChange={onWidthChange}
        top={
          chatOnly
            ? undefined
            : {
                title: "Description",
                icon: "doc",
                minHeight: DESCRIPTION_MIN_PX,
                ...pins.description,
                children: descriptionRegion,
              }
        }
      />
    );
  }

  if (chatOnly) return <ChatRegion {...shownChat} />;
  return (
    <SplitPane
      minTop={DESCRIPTION_MIN_PX}
      minBottom={160}
      fitTop={chat.messages.length > 0 ? 280 : 160}
      dividerLabel="Resize description and chat"
      top={descriptionRegion}
      bottom={<ChatRegion {...shownChat} />}
      bottomOpen={chatVisible}
    />
  );
}
