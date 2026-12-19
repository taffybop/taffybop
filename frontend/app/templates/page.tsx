import { WorkspaceGate } from "../workspace-gate";
import { ExtractionWorkspace } from "../extraction-workspace";

export default function TemplatesPage() {
  return <WorkspaceGate><ExtractionWorkspace view="templates" /></WorkspaceGate>;
}
