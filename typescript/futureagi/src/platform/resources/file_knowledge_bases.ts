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
import type { FileInput, RequestOptions } from "../transport";

const DEFAULT_KB_PAGE_SIZE = 100;
const MAX_KB_PAGES = 1000;

/** A file that JavaScript callers give on its own counts as a list of one. Undefined when there is nothing to upload. */
function uploads(file: FileInput[] | FileInput | null | undefined): { file: FileInput[] } | undefined {
  const files = [file ?? []].flat();
  return files.length > 0 ? { file: files } : undefined;
}

/** `client.fileKnowledgeBases`: every generated `fileKnowledgeBases.*` method, plus the hand-written additions in this file. */
export class FileKnowledgeBases extends FileKnowledgeBasesResource {
  create(params: FileKnowledgeBasesCreateParams, options?: RequestOptions): Promise<models.LegacyKnowledgeBaseCreateResult> {
    const files = uploads(params.file);
    const op = files ? ops.OP_FILE_KNOWLEDGE_BASES_CREATE : { ...ops.OP_FILE_KNOWLEDGE_BASES_CREATE, multipart: false };
    return this._t.call<models.LegacyKnowledgeBaseCreateResult>(op, { path: {}, query: {}, body: { name: params.name }, files }, options);
  }

  /** All file knowledge bases, or one page of them when `extraQuery` names a `page_size` or a `page_number` (from 0). */
  async list(options?: RequestOptions): Promise<models.LegacyKnowledgeBaseTableResult> {
    const { page_size, page_number } = options?.extraQuery ?? {};
    if (page_size != null || page_number != null) return super.list(options);

    let firstPage: models.LegacyKnowledgeBaseTableResult | null = null;
    const allRows: Array<models.LegacyKnowledgeBaseTableRow | null> = [];
    const seenIds = new Set<string>();
    let totalRows: number | null | undefined;
    let pagesFetched = 0;

    for (let pageNumber = 0; pageNumber < MAX_KB_PAGES; pageNumber += 1) {
      const page = await this._t.call<models.LegacyKnowledgeBaseTableResult>(
        ops.OP_FILE_KNOWLEDGE_BASES_LIST,
        { path: {}, query: { page_number: pageNumber, page_size: DEFAULT_KB_PAGE_SIZE } },
        options,
      );
      pagesFetched += 1;
      if (firstPage === null) firstPage = page;
      const pageRows = Array.isArray(page?.table_data) ? page.table_data : [];
      if (typeof page?.total_rows === "number") totalRows = page.total_rows;
      if (pageRows.length === 0) break;

      let added = 0;
      for (const row of pageRows) {
        const rid = row && typeof row.id === "string" && row.id ? row.id : null;
        if (rid !== null) {
          if (seenIds.has(rid)) continue;
          seenIds.add(rid);
        }
        allRows.push(row);
        added += 1;
      }
      if (added === 0) break;
      if (typeof totalRows === "number") {
        if (allRows.length >= totalRows) break;
      } else if (pageRows.length < DEFAULT_KB_PAGE_SIZE) {
        break;
      }
    }

    if (pagesFetched <= 1 && firstPage !== null) return firstPage;
    return {
      ...(firstPage ?? {}),
      table_data: allRows,
      total_rows: typeof totalRows === "number" ? totalRows : allRows.length,
    };
  }

  update(params: FileKnowledgeBasesUpdateParams, options?: RequestOptions): Promise<models.LegacyKnowledgeBaseMutationResult> {
    const files = uploads(params.file);
    const op = files ? ops.OP_FILE_KNOWLEDGE_BASES_UPDATE : { ...ops.OP_FILE_KNOWLEDGE_BASES_UPDATE, multipart: false };
    return this._t.call<models.LegacyKnowledgeBaseMutationResult>(op, { path: {}, query: {}, body: { kb_id: params.kb_id, name: params.name }, files }, options);
  }
}
