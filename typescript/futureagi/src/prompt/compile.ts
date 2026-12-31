import { MessageBase, PromptTemplate, Variables } from './types';

export interface CompileOptions {
  /** Leave out an empty system message, and give a message of text parts only as one string. */
  plainText?: boolean;
}

export type CompiledMessage = { role: string; content: string | any[] };

/** The messages of a template with the values of `variables` in the place of `{{name}}`. See `Prompt.compile`. */
export function compileMessages(
  messages: ReadonlyArray<MessageBase>,
  variables: Variables = {},
  { plainText = false }: CompileOptions = {},
): CompiledMessage[] {
  const substitute = (text: string): string =>
    text.replace(/\{\{([^{}]+)\}\}/g, (written, inner: string) => {
      const name = inner.trim();
      if (Object.prototype.hasOwnProperty.call(variables, name)) return String((variables as any)[name]);
      // The name of a variable without a value has no blanks around it, so that a later step finds `{{name}}`.
      return /^\w+$/.test(name) ? `{{${name}}}` : written;
    });

  const isPlainTextBlock = (part: any): boolean => {
    if (!part || typeof part !== 'object' || Array.isArray(part)) return false;
    if (part.type !== 'text' || typeof part.text !== 'string') return false;
    return Object.keys(part).every((k) => k === 'type' || k === 'text');
  };

  const normalizeContent = (content: any): string | any[] => {
    if (content === null || content === undefined) {
      return '';
    }
    if (typeof content === 'string') {
      return substitute(content);
    }
    if (Array.isArray(content)) {
      if (plainText && content.every(isPlainTextBlock)) {
        return content.map((part: any) => substitute(part.text)).join('');
      }
      return content.map((part: any) => {
        if (part && typeof part === 'object' && !Array.isArray(part) && typeof part.text === 'string') {
          return { ...part, text: substitute(part.text) };
        }
        if (typeof part === 'string') {
          return substitute(part);
        }
        return part;
      });
    }
    return substitute(String(content));
  };

  const isLeftOut = (role: string, content: string | any[]): boolean =>
    plainText && role === 'system' && typeof content === 'string' && content.trim() === '';

  const compiled: CompiledMessage[] = [];
  // A fallback that is a plain object can lack its messages.
  for (const msg of messages ?? []) {
    // Placeholder message support: { type: 'placeholder', name: 'messagesVar' }
    if ((msg as any).type === 'placeholder') {
      const ph = msg as any;
      const arr = (variables as any)?.[ph.name];
      if (Array.isArray(arr)) {
        for (const it of arr) {
          const r = it.role;
          const normalized = normalizeContent(it.content);
          if (isLeftOut(r, normalized)) continue;
          compiled.push({ role: r, content: normalized });
        }
        continue;
      }
      // if not provided, keep placeholder as-is
      compiled.push({ role: 'placeholder', content: [{ type: 'text', text: ph.name }] });
      continue;
    }

    const role: string = (msg as any).role;
    const normalized = normalizeContent((msg as any).content);
    if (isLeftOut(role, normalized)) {
      continue;
    }
    compiled.push({ role, content: normalized });
  }
  return compiled;
}

/** A template with `compile()`, as `Prompt.getTemplateByName` returns it. */
export class CompilablePromptTemplate extends PromptTemplate {
  /** The messages with the values of `variables`, the same as `new Prompt(template).compile(variables, options)`. */
  compile(variables: Variables = {}, options: CompileOptions = {}): CompiledMessage[] {
    return compileMessages(this.messages, variables, options);
  }
}

/** The template itself, with `compile()` when it has none. A copy is made only of one that cannot be changed. */
export function withCompile(template: PromptTemplate): CompilablePromptTemplate {
  const own = template as CompilablePromptTemplate;
  if (typeof own.compile === 'function') return own;
  if (!Object.isExtensible(template)) return new CompilablePromptTemplate(template);
  const { compile } = CompilablePromptTemplate.prototype;
  return Object.defineProperty(own, 'compile', { value: compile, enumerable: false, configurable: true, writable: true });
}
