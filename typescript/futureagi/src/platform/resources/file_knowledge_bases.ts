// Hand-written additions to `client.fileKnowledgeBases`.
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

import { FileKnowledgeBasesResource } from "./base";
import type { FileKnowledgeBasesCreateParams, FileKnowledgeBasesUpdateParams } from "./base";
import * as ops from "../_operations";
import type * as models from "../models";
import type { RequestOptions } from "../transport";

/** `client.fileKnowledgeBases`: every generated `fileKnowledgeBases.*` method, plus the hand-written additions in this file. */
export class FileKnowledgeBases extends FileKnowledgeBasesResource {
  create(params: FileKnowledgeBasesCreateParams, options?: RequestOptions): Promise<models.LegacyKnowledgeBaseCreateResult> {
    const op = params.file?.length ? ops.OP_FILE_KNOWLEDGE_BASES_CREATE : { ...ops.OP_FILE_KNOWLEDGE_BASES_CREATE, multipart: false };
    return this._t.call<models.LegacyKnowledgeBaseCreateResult>(op, { path: {}, query: {}, body: { name: params.name }, files: params.file?.length ? { file: params.file } : undefined }, options);
  }

  update(params: FileKnowledgeBasesUpdateParams, options?: RequestOptions): Promise<models.LegacyKnowledgeBaseMutationResult> {
    const op = params.file?.length ? ops.OP_FILE_KNOWLEDGE_BASES_UPDATE : { ...ops.OP_FILE_KNOWLEDGE_BASES_UPDATE, multipart: false };
    return this._t.call<models.LegacyKnowledgeBaseMutationResult>(op, { path: {}, query: {}, body: { kb_id: params.kb_id, name: params.name }, files: params.file?.length ? { file: params.file } : undefined }, options);
  }
}
