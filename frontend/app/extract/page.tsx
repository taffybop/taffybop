import { WorkspaceGate } from "../workspace-gate";
import { ExtractionWorkspace } from "../extraction-workspace";

export default function ExtractPage() {
  return <WorkspaceGate><ExtractionWorkspace /></WorkspaceGate>;
}
