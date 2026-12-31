enum HttpMethod {
    GET = "GET",
    POST = "POST",
    PUT = "PUT",
    DELETE = "DELETE",
    PATCH = "PATCH"
}

interface RequestConfig {
    /** Configuration for an HTTP request */
    method: HttpMethod;
    url: string;
    headers?: Record<string, string>;
    params?: Record<string, any>;
    /**
     * Sent as a multipart form, together with `data`. A value is a File, a Blob, bytes (a Buffer, a typed array or an
     * ArrayBuffer), a stream (of Node or of the web), a list of these, or text. A stream can be read only once, so
     * a form with one is not sent again after a failure.
     */
    files?: Record<string, any>;
    data?: Record<string, any>;
    json?: Record<string, any>;
    timeout?: number;
    /** Total attempts for this request. POST and PATCH are sent once unless explicitly set higher. */
    retry_attempts?: number;
    retry_delay?: number;
    responseType?: 'json' | 'text' | 'arraybuffer' | 'blob' | 'document' | 'stream';
}

enum ModelProvider {
    OPENAI = "openai",
    ANTHROPIC = "anthropic",
    GOOGLE = "google",
    GEMINI = "gemini",
    AZURE = "azure",
    AWS = "aws",
    COHERE = "cohere",
    FIREWORKS = "fireworks_ai",
    ANYSCALE = "anyscale",
    PERPLEXITY = "perplexity",
    DEEPINFRA = "deepinfra",
    OLLAMA = "ollama",
    CLOUDFLARE = "cloudflare",
    VOYAGE = "voyage",
    DATABRICKS = "databricks",
    TEXT_COMPLETION_OPENAI = "text-completion-openai",
    TEXT_COMPLETION_CODESTRAL = "text-completion-codestral",
    FIREWORKS_EMBEDDING = "fireworks_ai-embedding-models",
    VERTEX_AI_TEXT = "vertex_ai-text-models",
    VERTEX_AI_CHAT = "vertex_ai-chat-models",
    VERTEX_AI_CODE_TEXT = "vertex_ai-code-text-models",
    SAGEMAKER = "sagemaker",
    BEDROCK = "bedrock",
    TOGETHER_AI = "together_ai",
    MISTRAL = "mistral",
    DEEPSEEK = "deepseek",
    CODESTRAL = "codestral",
    GROQ = "groq",
    CEREBRAS = "cerebras",
    FRIENDLIAI = "friendliai",
    AZURE_AI = "azure_ai",
    HUGGINGFACE = "huggingface",
    VERTEX_AI = "vertex_ai",
    PALM = "palm",
    REPLICATE = "replicate",
    COHERE_CHAT = "cohere_chat",
    NLP_CLOUD = "nlp_cloud",
    OPENROUTER = "openrouter",
    ALEPH_ALPHA = "aleph_alpha",
    AI21 = "ai21",
    ELEVENLABS = "elevenlabs",
    DEEPGRAM = "deepgram",
    INWORLD = "inworld",
    RIME = "rime",
    NEUPHONIC = "neuphonic",
    HUME = "hume",
    CARTESIA = "cartesia",
    LMNT = "lmnt",
    TYPESAFE = "typesafe"
}

interface ApiKey {
    provider?: ModelProvider;
    key?: string;
}

export { HttpMethod, RequestConfig, ModelProvider, ApiKey };