/** What a file parameter accepts. A Node `Buffer` is a `Uint8Array`. */
export type Uploadable = Blob | Uint8Array | ArrayBuffer;

/** The multipart part for a file: `FormData` writes anything that is not a Blob as a string. */
export function toBlob(file: Uploadable): Blob {
  return file instanceof Blob ? file : new Blob([file]);
}
