import { useContext, useMemo, type ReactNode } from "react";
import { FileViewerContext, type OpenFileOptions } from "@/shell/FileViewerContext";
import { citedFilePosition } from "@/shell/filePositionState";
import { useWorkspaceEnvironment } from "@/hooks/useWorkspaceChangedFiles";
import { getSessionSharePath } from "@/lib/shareLink";
import { useNavigate } from "@/lib/routing";

export function SegmentFiles({ sessionId, children }: { sessionId: string; children: ReactNode }) {
  const viewer = useContext(FileViewerContext);
  if (!viewer || viewer.conversationId === sessionId) return children;
  return <OtherWorkspace sessionId={sessionId}>{children}</OtherWorkspace>;
}

function OtherWorkspace({ sessionId, children }: { sessionId: string; children: ReactNode }) {
  const viewer = useContext(FileViewerContext);
  const navigate = useNavigate();
  const { data } = useWorkspaceEnvironment(sessionId);
  const value = useMemo(
    () =>
      viewer && {
        ...viewer,
        conversationId: sessionId,
        workspaceRoot: data?.root ?? null,
        workspaceHome: data?.home ?? null,
        sessionHostId: null,
        viewingFilePath: null,
        isChangedPath: () => false,
        openFolder: undefined,
        openFile: (path: string, options?: OpenFileOptions) => {
          const go = () => {
            const position = citedFilePosition(options);
            const params = new URLSearchParams();
            for (const [key, coordinate] of Object.entries(position ?? {}))
              params.set(key, String(coordinate));
            navigate(getSessionSharePath(sessionId, path) + (params.size ? `&${params}` : ""));
          };
          // Identical relative paths in two workspaces still leave the current editor.
          if (viewer.guardFileNavigation) viewer.guardFileNavigation(null, options, go);
          else go();
        },
      },
    [viewer, navigate, sessionId, data],
  );
  return <FileViewerContext.Provider value={value}>{children}</FileViewerContext.Provider>;
}
