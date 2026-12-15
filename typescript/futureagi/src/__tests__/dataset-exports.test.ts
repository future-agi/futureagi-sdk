import {
  Dataset,
  DataTypeChoices,
  ModelTypes,
  SourceChoices,
  createCell,
  createColumn,
  createRow,
  type DatasetConfig,
} from "../index";

describe("package root dataset exports", () => {
  test("exports ModelTypes alongside Dataset and DataTypeChoices from the package root", () => {
    expect(Dataset).toBeDefined();
    expect(DataTypeChoices.TEXT).toBe("text");
    expect(SourceChoices.OTHERS).toBe("OTHERS");
    expect(ModelTypes).toBeDefined();
    expect(ModelTypes.GENERATIVE_LLM).toBe("GenerativeLLM");
    expect(ModelTypes.GENERATIVE_IMAGE).toBe("GenerativeImage");
    expect(createColumn).toBeInstanceOf(Function);
    expect(createRow).toBeInstanceOf(Function);
    expect(createCell).toBeInstanceOf(Function);
  });

  test("supports create-dataset snippet config using root-exported ModelTypes", () => {
    const config: DatasetConfig = {
      name: "support-evals",
      model_type: ModelTypes.GENERATIVE_LLM,
    };
    expect(config.model_type).toBe("GenerativeLLM");
  });
});
