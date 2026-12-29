"use client";

import { RotateCcw, RotateCw } from "lucide-react";
import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from "react";

export type PdfViewerHandle = { jumpTo: (page: number) => void };

type PdfPageView = {
  rotation?: number;
  update: (args: { rotation?: number }) => void;
};

type PdfViewerApp = {
  page: number;
  pdfViewer?: {
    pagesCount: number;
    getPageView?: (index: number) => PdfPageView | undefined;
    update?: () => void;
  };
  eventBus?: { on: (name: string, cb: () => void) => void };
};

// Keep the pdf.js viewer's genuinely useful tools (zoom, find, print, download, page nav, sidebar) -
// reviewers rely on them while reading records. Hide ONLY the PDF markup EDITORS (Highlight / Text /
// Draw / Add images), which annotate the source PDF and have no place in review, and pdf.js's OWN
// rotate buttons, which turn the WHOLE document: no record on the box is wholly sideways (0 of 1,177
// on 2026-12-29), so a document-wide turn rights one page and lays the other hundred on their side.
// Worse, pdf.js applies it by writing every page's rotation, which would wipe the per-page turns the
// header buttons below make. One control, one meaning: the header turns the page being read.
// pdf.js styles these with a higher-specificity rule, so an injected stylesheet loses; setting
// display:none INLINE (with !important) on each element wins. Applied on load + a few polls (pdf.js
// renders its UI async).
const HIDDEN_SELECTORS = [
  "#editorModeButtons",
  "#editorModeSeparator",
  "#pageRotateCw",
  "#pageRotateCcw",
];

function hideViewerTools(doc: Document) {
  for (const sel of HIDDEN_SELECTORS) {
    (doc.querySelector(sel) as HTMLElement | null)?.style.setProperty("display", "none", "important");
  }
  // The rotate pair leaves a separator behind it with nothing above it; take that too.
  const after = doc.querySelector("#pageRotateCcw")?.nextElementSibling;
  if (after?.classList.contains("horizontalToolbarSeparator")) {
    (after as HTMLElement).style.setProperty("display", "none", "important");
  }
}

/** The vendored pdf.js viewer's URL for `file` (already URL-encoded), opened at `page`. */
function viewerSrc(file: string, page: number): string {
  return `/pdfjs/web/viewer.html?file=${file}#page=${page}`;
}

/**
 * PDF pane: the vendored pdf.js viewer (public/pdfjs) in an iframe, with its default UI hidden so
 * only the pages show in a dark well under a slim "Page N of M" header. Row-click navigation calls
 * the viewer's programmatic page API (Chrome's native viewer ignores #page after first load).
 * Same-origin: the viewer fetches /api/documents/{id}/pdf with the session cookie, and lets us
 * inject the chrome-hiding CSS, read the current page for the header, and turn a sideways page.
 */
export const PdfViewer = forwardRef<PdfViewerHandle, { documentId: string; filename?: string }>(
  function PdfViewer({ documentId, filename }, ref) {
    const frameRef = useRef<HTMLIFrameElement>(null);
    const lastPage = useRef(1);
    const [pageInfo, setPageInfo] = useState({ page: 1, total: 0 });
    const file = encodeURIComponent(`/api/documents/${documentId}/pdf`);

    function viewerApp(): PdfViewerApp | null {
      try {
        const win = frameRef.current?.contentWindow as unknown as {
          PDFViewerApplication?: PdfViewerApp;
        } | null;
        return win?.PDFViewerApplication ?? null;
      } catch {
        return null; // still booting
      }
    }

    // Trim the hidden tools + start tracking the current page once the viewer boots.
    function onLoad() {
      const doc = frameRef.current?.contentDocument;
      if (doc) hideViewerTools(doc);
      const app = viewerApp();
      const sync = () => {
        const a = viewerApp();
        if (a?.pdfViewer?.pagesCount) {
          setPageInfo({ page: a.page || 1, total: a.pdfViewer.pagesCount });
        }
      };
      app?.eventBus?.on("pagechanging", sync);
      app?.eventBus?.on("pagesloaded", sync);
      sync();
    }

    /**
     * Turn the page being read by `delta` degrees, that page alone. pdf.js keeps the turn on the
     * page's own view object, which outlives scrolling, and a zoom pass carries no rotation of its
     * own, so the page stays turned until the reader turns it back or opens another record. The
     * turn adds to whatever rotation the PDF itself declares for the page, so a page the scanner
     * already marked keeps reading the right way up.
     */
    const rotateBy = useCallback((delta: number) => {
      const app = viewerApp();
      const viewer = app?.pdfViewer;
      if (!app || !viewer) return; // still booting
      const page = app.page || 1;
      // No view means the document is not open yet, or pdf.js has not built that page: nothing to turn.
      const view = viewer.getPageView?.(page - 1);
      if (!view) return;
      view.update({ rotation: ((((view.rotation ?? 0) + delta) % 360) + 360) % 360 });
      viewer.update?.();
      // Turning changes the page's height, so the reader would otherwise drift onto its neighbour.
      app.page = page;
    }, []);

    useImperativeHandle(
      ref,
      () => ({
        jumpTo(page: number) {
          const app = viewerApp();
          if (app?.pdfViewer?.pagesCount) {
            // Always re-apply once the viewer is live: the reader may have scrolled away since the
            // last jump, so re-clicking the same row must bring them back to its first page.
            lastPage.current = page;
            app.page = page;
            setPageInfo((p) => ({ ...p, page }));
            return;
          }
          if (page === lastPage.current) return; // not ready: don't reload the iframe for a no-op
          lastPage.current = page;
          const frame = frameRef.current;
          if (frame) frame.src = viewerSrc(file, page); // viewer not ready yet: (re)load opened at the page
        },
      }),
      [file],
    );

    // Fallback poll: some pdf.js builds fire events before our listener attaches on first load;
    // also re-hide the trimmed tools in case the viewer re-rendered them after our onLoad pass.
    useEffect(() => {
      const id = setInterval(() => {
        const doc = frameRef.current?.contentDocument;
        if (doc) hideViewerTools(doc);
        const a = viewerApp();
        if (a?.pdfViewer?.pagesCount) {
          setPageInfo((prev) => {
            const next = { page: a.page || prev.page, total: a.pdfViewer!.pagesCount };
            return next.page === prev.page && next.total === prev.total ? prev : next;
          });
        }
      }, 1000);
      return () => clearInterval(id);
    }, []);

    return (
      <div className="pdf-pane">
        <div className="pdf-pane-head">
          <span className="pdf-pane-name">{filename || "Document"}</span>
          <span className="pdf-pane-page">
            Page {pageInfo.page}
            {pageInfo.total ? ` of ${pageInfo.total}` : ""}
          </span>
          <span className="pdf-pane-tools">
            <button
              type="button"
              className="pdf-pane-rotate"
              title="Turn this page to the left"
              aria-label="Turn this page to the left"
              onClick={() => rotateBy(-90)}
            >
              <RotateCcw aria-hidden="true" />
            </button>
            <button
              type="button"
              className="pdf-pane-rotate"
              title="Turn this page to the right"
              aria-label="Turn this page to the right"
              onClick={() => rotateBy(90)}
            >
              <RotateCw aria-hidden="true" />
            </button>
          </span>
        </div>
        <iframe id="pdfFrame" ref={frameRef} title="PDF viewer" src={viewerSrc(file, 1)} onLoad={onLoad} />
      </div>
    );
  },
);
