// Hand-written additions to `client.models`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.
//
//   export class Datasets extends DatasetsResource {
//     async getByName(name: string) {
//       ...                                              // compose generated methods, or
//       return this._t.raw("GET", "/some/path/", {});    // call an endpoint the catalog lacks
//     }
//   }

import type { ModelListResponse } from "../models";
import type { RequestOptions } from "../transport";
import { ModelsResource, type ModelsListParams } from "./base";

/** `client.models`: every generated `models.*` method, plus the hand-written additions in this file. */
export class Models extends ModelsResource {
  /**
   * List the LLM models available to prompts and evaluations, with their providers. The request options are the second
   * argument; without one, they are also read from the first, where they were in 0.4.0.
   */
  override list(params?: ModelsListParams | RequestOptions, options?: RequestOptions): Promise<ModelListResponse> {
    return super.list((params ?? {}) as ModelsListParams, options ?? (params as RequestOptions));
  }
}
