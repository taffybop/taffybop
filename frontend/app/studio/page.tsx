import { WorkspaceGate } from "../workspace-gate";
import { DocumentsWorkspace } from "../documents-workspace";

export default function StudioPage() {
  return <WorkspaceGate><DocumentsWorkspace /></WorkspaceGate>;
}
