import { act, fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
import { describe, expect, it, vi } from "vitest";

import { PdfViewer, type PdfViewerHandle } from "@/components/review/pdf-viewer";

/** Stand in for the pdf.js viewer the iframe would boot in a real browser (jsdom loads nothing). */
function stubViewerWindow(iframe: HTMLIFrameElement, app: unknown) {
  Object.defineProperty(iframe, "contentWindow", {
    value: app ? { PDFViewerApplication: app } : {},
    configurable: true,
  });
}

function renderViewer() {
  const ref = createRef<PdfViewerHandle>();
  const { container } = render(<PdfViewer ref={ref} documentId="d1" filename="record.pdf" />);
  return { ref, iframe: container.querySelector("iframe") as HTMLIFrameElement };
}

describe("PdfViewer.jumpTo", () => {
  it("re-applies the page even when the reader scrolled away since the last jump", () => {
    const { ref, iframe } = renderViewer();
    const app = { page: 1, pdfViewer: { pagesCount: 9 } };
    stubViewerWindow(iframe, app);

    act(() => ref.current?.jumpTo(7));
    expect(app.page).toBe(7);
    // The page total only lands via the viewer's own events, so the header shows the page alone.
    expect(screen.getByText(/Page 7/)).toBeInTheDocument();

    app.page = 2; // the reader scrolls off to another page
    act(() => ref.current?.jumpTo(7)); // clicking the same row must bring them back
    expect(app.page).toBe(7);
  });

  it("opens the iframe at the page while the viewer is still booting, but only once", () => {
    const { ref, iframe } = renderViewer();
    stubViewerWindow(iframe, null); // no PDFViewerApplication yet

    act(() => ref.current?.jumpTo(3));
    expect(iframe.src).toContain("#page=3");

    iframe.src = "about:blank#sentinel"; // a second identical jump must not reload the iframe
    act(() => ref.current?.jumpTo(3));
    expect(iframe.src).toBe("about:blank#sentinel");
  });
});

/** The controls pdf.js renders that this pane hides - the markup editors and pdf.js's own
 *  document-wide rotate pair. Returned so a test can assert on the elements themselves rather than
 *  on a selector that may match nothing. */
function plantMarkupTools(iframe: HTMLIFrameElement) {
  const doc = iframe.contentDocument as Document;
  // jsdom never fetches the iframe's src, so the document it hands back is genuinely empty - no
  // documentElement and no body - unlike the booted viewer this stands in for.
  let host = doc.body;
  if (!host) {
    const html = doc.documentElement ?? doc.appendChild(doc.createElement("html"));
    host = html.appendChild(doc.createElement("body"));
  }
  const ids = ["editorModeButtons", "editorModeSeparator", "pageRotateCw", "pageRotateCcw"];
  const made = ids.map((id) => {
    const el = doc.createElement("div");
    el.id = id;
    host.append(el);
    return el;
  });
  // pdf.js puts a separator after the rotate pair; with the pair gone it would hang there alone.
  const afterRotate = doc.createElement("div");
  afterRotate.className = "horizontalToolbarSeparator";
  host.append(afterRotate);
  // Assert the scaffolding did its job: if these are not reachable by the selector the component
  // uses, the test below would report "not hidden" and read as a defect in the component.
  for (const id of ids) {
    if (!doc.querySelector(`#${id}`)) throw new Error(`test setup failed: ${id} is not in the document`);
  }
  return {
    buttons: made[0],
    separator: made[1],
    rotateCw: made[2],
    rotateCcw: made[3],
    afterRotate,
  };
}

/** A stand-in pdf.js application whose event bus records its subscribers, so a test can fire the
 *  viewer's own events rather than reaching into the component. */
function viewerApp(page: number, pagesCount: number) {
  const handlers: Record<string, () => void> = {};
  return {
    app: { page, pdfViewer: { pagesCount }, eventBus: { on: (n: string, cb: () => void) => void (handlers[n] = cb) } },
    handlers,
  };
}

describe("PdfViewer chrome", () => {
  it("hides the PDF markup editors once the viewer loads", () => {
    // Highlight / Text / Draw annotate the SOURCE record. They have no place in review, and pdf.js
    // styles them with a higher-specificity rule, so they are hidden inline - which is exactly the
    // kind of thing that stops working silently when the vendored viewer is updated.
    const { iframe } = renderViewer();
    const { buttons, separator } = plantMarkupTools(iframe);
    stubViewerWindow(iframe, null);

    fireEvent.load(iframe);

    expect(buttons.style.display).toBe("none");
    expect(separator.style.display).toBe("none");
  });

  it("shows the page the viewer reports, and follows it as the reader scrolls", () => {
    const { iframe } = renderViewer();
    const { app, handlers } = viewerApp(3, 12);
    stubViewerWindow(iframe, app);

    fireEvent.load(iframe);
    expect(screen.getByText(/Page 3 of 12/)).toBeInTheDocument();

    app.page = 9;
    act(() => handlers.pagechanging());
    expect(screen.getByText(/Page 9 of 12/)).toBeInTheDocument();
  });
});

describe("PdfViewer fallback poll", () => {
  it("trims and syncs without a load event, for builds that fire their events too early", () => {
    // Some pdf.js builds emit pagesloaded before our listener attaches, so onLoad alone would leave
    // the header stuck at "Page 1" and the markup editors on screen. The poll is the only thing
    // covering that, and it is invisible until it is gone.
    vi.useFakeTimers();
    try {
      const { iframe } = renderViewer();
      const { buttons } = plantMarkupTools(iframe);
      const { app } = viewerApp(5, 20);
      stubViewerWindow(iframe, app);

      // Deliberately NO load event.
      act(() => void vi.advanceTimersByTime(1000));

      expect(buttons.style.display).toBe("none");
      expect(screen.getByText(/Page 5 of 20/)).toBeInTheDocument();
    } finally {
      // Restored in-test: a fake clock leaking into the rest of this suite would surface as the
      // recorded use-review-workflow debounce flake and be blamed on it.
      vi.useRealTimers();
    }
  });
});

/** A stand-in pdf.js application that can be turned: one view object per page, each remembering the
 *  rotation written to it exactly as pdf.js's own PDFPageView.update does, plus a recording `page`
 *  setter so a test can see the pane re-assert the page after the turn changed its height. */
function rotatableApp(page: number, pagesCount: number) {
  const views = Array.from({ length: pagesCount }, () => {
    const view = {
      rotation: 0,
      update({ rotation }: { rotation?: number }) {
        if (typeof rotation === "number") view.rotation = rotation;
      },
    };
    return view;
  });
  const pageWrites: number[] = [];
  let current = page;
  let redraws = 0;
  const app = {
    get page() {
      return current;
    },
    set page(value: number) {
      current = value;
      pageWrites.push(value);
    },
    pdfViewer: {
      pagesCount,
      getPageView: (index: number) => views[index],
      update: () => void (redraws += 1),
    },
    eventBus: { on: () => {} },
  };
  return { app, views, pageWrites, redraws: () => redraws };
}

function turn(direction: "left" | "right") {
  fireEvent.click(screen.getByRole("button", { name: new RegExp(`to the ${direction}`, "i") }));
}

describe("PdfViewer page rotation", () => {
  it("turns the page being read and leaves every other page where it was", () => {
    // Records arrive with the odd page scanned sideways - a page here and there, never the whole
    // file - so the turn has to land on that page alone. pdf.js's own rotate turns the document,
    // which is why it is hidden and this exists.
    const { iframe } = renderViewer();
    const { app, views } = rotatableApp(4, 6);
    stubViewerWindow(iframe, app);
    fireEvent.load(iframe);

    turn("right");

    expect(views.map((v) => v.rotation)).toEqual([0, 0, 0, 90, 0, 0]);
  });

  it("turns the other way, and keeps the angle between 0 and 270 either way round", () => {
    // pdf.js clones the viewport with whatever angle it is handed; a bare subtraction would hand it
    // -90 on the first left turn, and a bare addition 360 on the fourth right turn.
    const { iframe } = renderViewer();
    const { app, views } = rotatableApp(1, 1);
    stubViewerWindow(iframe, app);
    fireEvent.load(iframe);

    turn("left");
    expect(views[0].rotation).toBe(270);

    turn("left");
    expect(views[0].rotation).toBe(180);

    turn("right");
    turn("right");
    expect(views[0].rotation).toBe(0);
  });

  it("adds to the turn already on the page rather than replacing it", () => {
    const { iframe } = renderViewer();
    const { app, views } = rotatableApp(2, 3);
    views[1].rotation = 90; // the reader turned this page a moment ago
    stubViewerWindow(iframe, app);
    fireEvent.load(iframe);

    turn("right");

    expect(views[1].rotation).toBe(180);
  });

  it("redraws, and holds the reader on the page whose height just changed", () => {
    // Turning a page changes how tall it is, so everything below it shifts and the reader would
    // drift onto the next page. Re-asserting the page scrolls it back into view.
    const { iframe } = renderViewer();
    const { app, pageWrites, redraws } = rotatableApp(4, 6);
    stubViewerWindow(iframe, app);
    fireEvent.load(iframe);

    turn("right");

    expect(redraws()).toBe(1);
    expect(pageWrites).toEqual([4]);
  });

  it("does nothing while the viewer is still booting", () => {
    const { iframe } = renderViewer();
    stubViewerWindow(iframe, null); // no PDFViewerApplication yet
    fireEvent.load(iframe);

    turn("right"); // must not throw

    expect(screen.getByRole("button", { name: /to the right/i })).toBeInTheDocument();
  });

  it("does nothing before the document is open, or before the page itself is built", () => {
    const { iframe } = renderViewer();
    const { app, redraws } = rotatableApp(1, 0); // pagesCount 0: no document yet
    stubViewerWindow(iframe, app);
    fireEvent.load(iframe);
    turn("right");
    expect(redraws()).toBe(0);

    const built = rotatableApp(9, 3); // the reader is on a page pdf.js has not built a view for
    stubViewerWindow(iframe, built.app);
    turn("right");
    expect(built.redraws()).toBe(0);
  });
});

describe("PdfViewer hides pdf.js's own rotate", () => {
  it("hides the document-wide rotate pair and the separator left behind it", () => {
    // Two rotate controls would fight: pdf.js's writes a rotation onto EVERY page, wiping the
    // per-page turns above. Hidden inline for the same reason as the markup editors - pdf.js's own
    // rule outranks an injected stylesheet - so this stops working silently on a viewer upgrade.
    const { iframe } = renderViewer();
    const { rotateCw, rotateCcw, afterRotate } = plantMarkupTools(iframe);
    stubViewerWindow(iframe, null);

    fireEvent.load(iframe);

    expect(rotateCw.style.display).toBe("none");
    expect(rotateCcw.style.display).toBe("none");
    expect(afterRotate.style.display).toBe("none");
  });

  it("leaves a separator that is not the rotate pair's alone", () => {
    // The walk is "the element after #pageRotateCcw, if it is a separator". A viewer upgrade that
    // puts something else there must not have it hidden by accident.
    const { iframe } = renderViewer();
    const { rotateCcw } = plantMarkupTools(iframe);
    const next = iframe.contentDocument!.createElement("div");
    next.id = "someOtherButton";
    rotateCcw.after(next);
    stubViewerWindow(iframe, null);

    fireEvent.load(iframe);

    expect(next.style.display).toBe("");
  });
});
