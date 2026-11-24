import { WorkspaceGate } from "../workspace-gate";
import { KnowledgeStudio } from "../knowledge-studio";

export default function KnowledgePage() {
  return <WorkspaceGate><KnowledgeStudio /></WorkspaceGate>;
}
