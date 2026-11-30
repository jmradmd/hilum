/** RFC 8785 canonical JSON for JSON-compatible ECMAScript values. */

function serializeString(value: string): string {
  if (/[\uD800-\uDFFF]/u.test(value)) {
    throw new TypeError("JCS strings must contain valid Unicode");
  }
  return JSON.stringify(value);
}

function serialize(value: unknown, ancestors: Set<object>): string {
  if (value === null || typeof value === "boolean") return JSON.stringify(value);
  if (typeof value === "string") return serializeString(value);
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new TypeError("JCS numbers must be finite");
    return JSON.stringify(value);
  }
  if (typeof value !== "object") throw new TypeError("Expected a JSON value");
  if (ancestors.has(value)) throw new TypeError("JCS does not support cyclic objects");

  ancestors.add(value);
  try {
    if (Array.isArray(value)) {
      const items: string[] = [];
      for (let index = 0; index < value.length; index++) {
        if (!Object.hasOwn(value, index)) throw new TypeError("JCS arrays must be dense");
        items.push(serialize(value[index], ancestors));
      }
      return "[" + items.join(",") + "]";
    }
    const prototype: unknown = Object.getPrototypeOf(value);
    if (prototype !== Object.prototype && prototype !== null) {
      throw new TypeError("Expected a plain JSON object");
    }
    const object = value as Record<string, unknown>;
    const entries = Object.keys(object).sort().map(
      key => serializeString(key) + ":" + serialize(object[key], ancestors),
    );
    return "{" + entries.join(",") + "}";
  } finally {
    ancestors.delete(value);
  }
}

export function canonicalize(value: unknown): string {
  return serialize(value, new Set());
}

export function canonicalizeBytes(value: unknown): Uint8Array {
  return new TextEncoder().encode(canonicalize(value));
}
