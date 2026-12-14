import type { CustomModel } from "@/api/config"
import { useCustomModels } from "@/lib/model-catalog"

export const MODEL_LIST_ID = "llm-models"

/** Keep the input free-text; suggestions submit the requested model ID. */
export function ModelListDatalist({ draftModels }: { draftModels?: CustomModel[] }) {
  const models = useCustomModels(draftModels)
  return (
    <datalist id={MODEL_LIST_ID}>
      {models.map(({ requested_model, display_name }) => (
        <option key={requested_model} value={requested_model} label={display_name} />
      ))}
    </datalist>
  )
}
