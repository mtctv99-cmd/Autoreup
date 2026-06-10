import { Card, EmptyState } from "../components/ui";
import { Palette } from "../lib/icons";

function RenderStudioPage() {
  return (
    <div className="space-y-5">
      <h1 className="text-lg font-semibold text-content">Render Studio</h1>
      <Card inset>
        <EmptyState
          icon={Palette}
          title="Render Studio"
          description="Configure render profiles, resolution presets, and overlay templates. Visit Settings to configure."
        />
      </Card>
    </div>
  );
}

export { RenderStudioPage };
