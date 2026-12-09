/**
 * Schema Upgrade Utility Functions
 * Helper utilities for comparing JSON Schemas, resolving dotted paths,
 * evaluating allOf conditions, and building reduced forms during resource upgrades.
 */

// Utility to check if a path part name is a prototype property
export const partGuard = (part: string): boolean =>
  part === "__proto__" || part === "constructor" || part === "prototype";

export const clonePropertyValues = <T>(value: T): T => {
  if (typeof structuredClone === "function") {
    return structuredClone(value);
  }
  return JSON.parse(JSON.stringify(value)) as T;
};

// Inline local references such as "#/$defs/settings" so that discovery, lookup and required-field checks see the
// same properties as the validator. A reference that points back into its own chain is left as it is.
export const resolveLocalRefs = (schema: any): any => {
  const resolve = (node: any, chain: string[]): any => {
    if (Array.isArray(node)) return node.map((item) => resolve(item, chain));
    if (!node || typeof node !== "object") return node;
    const ref = node.$ref;
    if (typeof ref === "string" && ref.startsWith("#/")) {
      if (chain.includes(ref)) return node;
      let target: any = schema;
      for (const part of ref.slice(2).split("/")) {
        target = target?.[part.replace(/~1/g, "/").replace(/~0/g, "~")];
      }
      if (target && typeof target === "object") {
        const { $ref: _ignored, ...siblings } = node;
        return resolve({ ...target, ...siblings }, [...chain, ref]);
      }
      return node;
    }
    return Object.fromEntries(Object.entries(node).map(([key, value]) => [key, resolve(value, chain)]));
  };
  return resolve(schema, []);
};

const getAllPropertyKeysFromSchemaNode = (schema: any, prefix = "", data: any = undefined): string[] => {
  if (!schema || typeof schema !== "object") return [];
  let keys = getAllPropertyKeys(schema.properties, prefix, data);
  for (const condition of schema.allOf ?? []) {
    keys = keys.concat(getAllPropertyKeysFromSchemaNode(condition?.then, prefix, data));
    keys = keys.concat(getAllPropertyKeysFromSchemaNode(condition?.else, prefix, data));
  }
  return keys;
};

// Utility to get all property keys from template schema's properties object recursively, flattening nested if needed
export const getAllPropertyKeys = (properties: any, prefix = "", data: any = undefined): string[] => {
  if (!properties) return [];
  let keys: string[] = [];
  for (const [key, value] of Object.entries(properties)) {
    if (partGuard(key)) continue;
    const currentData = data && typeof data === "object" ? data[key] : undefined;
    if (value && typeof value === "object" && (value as any).items && typeof (value as any).items === "object") {
      keys.push(prefix + key);
      if (Array.isArray(currentData) && (value as any).items.properties) {
        currentData.forEach((_item: any, index: number) => {
          keys = keys.concat(
            getAllPropertyKeysFromSchemaNode((value as any).items, `${prefix + key}.${index}.`, _item),
          );
        });
      }
    } else if (value && typeof value === "object" && "properties" in value) {
      // Include the object container itself so required-object detection works, then recurse into children.
      // Array item properties are traversed with indexed paths such as "items.0.value".
      keys.push(prefix + key);
      keys = keys.concat(getAllPropertyKeysFromSchemaNode(value, prefix + key + ".", currentData));
    } else {
      keys.push(prefix + key);
    }
  }
  return keys;
};

// Utility to get a nested value from an object using a dotted path (e.g. "parent.child")
export const getNestedValue = (obj: any, path: string): any => {
  const parts = path.split(".");
  let current = obj;
  for (const part of parts) {
    if (partGuard(part)) {
      return undefined;
    }
    if (current === null || current === undefined) return undefined;
    current = current[part];
  }
  return current;
};

// Utility to set a nested value in an object using a dotted path (e.g. "parent.sibling")
const cloneValueForSchema = (value: any, schema: any): any => {
  if (Array.isArray(value)) return value.map((item) => cloneValueForSchema(item, schema?.items));
  if (!value || typeof value !== "object" || !schema?.properties) return clonePropertyValues(value);
  const result: Record<string, any> = {};
  for (const key of Object.keys(schema.properties)) {
    if (partGuard(key) || value[key] === undefined) continue;
    result[key] = cloneValueForSchema(value[key], schema.properties[key]);
  }
  return result;
};

const cloneArrayValuesForSchema = (value: any[], schema: any): any[] => cloneValueForSchema(value, schema);

export const setNestedValue = (obj: any, path: string, value: any, source?: any, sourceSchema?: any): void => {
  const parts = path.split(".");
  let current = obj;
  let currentSource = source;
  let currentSchema = sourceSchema;
  for (let i = 0; i < parts.length - 1; i++) {
    const part = parts[i];
    if (partGuard(part)) {
      return;
    }
    const sourceValue = currentSource && typeof currentSource === "object" ? currentSource[part] : undefined;
    if (!(part in current) || typeof current[part] !== "object" || current[part] === null) {
      current[part] = Array.isArray(sourceValue)
        ? cloneArrayValuesForSchema(sourceValue, currentSchema?.properties?.[part] ?? currentSchema?.items)
        : {};
    }
    current = current[part];
    currentSource = sourceValue;
    currentSchema = currentSchema?.properties?.[part] ?? currentSchema?.items;
  }
  const lastPart = parts[parts.length - 1];
  if (!partGuard(lastPart)) {
    current[lastPart] = value;
  }
};

// Utility to deeply merge two property objects (e.g. existing resource properties and new property values)
export const mergePropertyValues = (existing: any, updated: any): any => {
  if (!existing || typeof existing !== "object") return updated || {};
  if (!updated || typeof updated !== "object") return existing || {};
  const result: any = { ...existing };
  for (const key of Object.keys(updated)) {
    if (partGuard(key)) continue;
    if (
      updated[key] &&
      typeof updated[key] === "object" &&
      !Array.isArray(updated[key]) &&
      existing[key] &&
      typeof existing[key] === "object" &&
      !Array.isArray(existing[key])
    ) {
      result[key] = mergePropertyValues(existing[key], updated[key]);
    } else {
      result[key] = updated[key];
    }
  }
  return result;
};

// Utility to get schema property from properties object using a dotted path
export const getSchemaPropertyFromProperties = (properties: any, path: string): any => {
  const parts = path.split(".");
  let current = properties;
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (partGuard(part)) {
      return null;
    }
    if (/^\d+$/.test(part)) {
      continue;
    }
    if (!current || !current[part]) return null;
    if (i === parts.length - 1) {
      return current[part];
    }
    if (current[part].items && /^\d+$/.test(parts[i + 1])) {
      current = current[part].items.properties || current[part].items;
    } else if (current[part].properties) {
      current = current[part].properties;
    } else {
      return null;
    }
  }
  return null;
};

// Utility to get schema property from template (both properties and allOf) using a dotted path
export const getSchemaProperty = (template: any, path: string): any => {
  const find = (schema: any, parts: string[]): any => {
    if (!schema || parts.length === 0) return null;
    const [part, ...remainingParts] = parts;
    if (!partGuard(part) && !/^\d+$/.test(part) && schema.properties?.[part]) {
      const property = schema.properties[part];
      return remainingParts.length === 0 ? property : find(property, remainingParts);
    }
    if (/^\d+$/.test(part) && schema.items) return find(schema.items, remainingParts);
    for (const condition of schema.allOf ?? []) {
      const result = find(condition?.then, parts) || find(condition?.else, parts);
      if (result) return result;
    }
    return null;
  };
  return find(template, path.split("."));
};

// Utility to get nested uiSchema object using a dotted path
export const getNestedUiSchema = (uiSchema: any, path: string): any => {
  const parts = path.split(".");
  let current = uiSchema;
  for (const part of parts) {
    if (partGuard(part)) {
      return undefined;
    }
    if (current === null || current === undefined) return undefined;
    current = current[part];
  }
  return current;
};

// Utility to check if a simple JSON Schema condition matches the current state
export const matchesIfCondition = (ifSchema: any, state: any): boolean => {
  if (!ifSchema || typeof ifSchema !== "object") return false;
  const required: string[] = Array.isArray(ifSchema.required) ? ifSchema.required : [];
  if (required.some((key) => getNestedValue(state, key) === undefined)) return false;
  for (const [key, cond] of Object.entries(ifSchema.properties ?? {})) {
    const val = getNestedValue(state, key);
    // JSON Schema: an absent property satisfies `properties` unless it is also required.
    if (val === undefined) continue;
    if (cond && typeof cond === "object") {
      if ("const" in (cond as any)) {
        if (val !== (cond as any).const) return false;
      } else if ("enum" in (cond as any) && Array.isArray((cond as any).enum)) {
        if (!(cond as any).enum.includes(val)) return false;
      } else {
        // treat only undefined/null as missing; allow false, 0, and empty string as valid values
        if (val === undefined || val === null) return false;
      }
    } else {
      // treat only undefined/null as missing; allow false, 0, and empty string as valid values
      if (val === undefined || val === null) return false;
    }
  }
  return true;
};

// Utility to check if a nested property (dotted path) is required in the schema given the current form state
export const isPropertyRequiredInState = (templateSchema: any, path: string, state: any): boolean => {
  if (!templateSchema) return false;

  const parts = path.split(".");
  let currentSchema = templateSchema;
  let currState = state;

  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (!currentSchema) return false;

    if (/^\d+$/.test(part) && currentSchema.items) {
      currentSchema = currentSchema.items;
      currState = currState ? currState[part] : undefined;
      continue;
    }

    let isPartRequired = currentSchema.required && currentSchema.required.includes(part);

    if (currentSchema.allOf) {
      for (const condition of currentSchema.allOf) {
        if (matchesIfCondition(condition.if, currState)) {
          if (condition.then && condition.then.required && condition.then.required.includes(part)) {
            isPartRequired = true;
          }
        } else {
          if (condition.else && condition.else.required && condition.else.required.includes(part)) {
            isPartRequired = true;
          }
        }
      }
    }

    if (i === parts.length - 1) {
      return !!isPartRequired;
    }

    const isPartPresent = currState && currState[part] !== undefined && currState[part] !== null;
    if (!isPartRequired && !isPartPresent) {
      return false;
    }

    let nextSchema = currentSchema.properties ? currentSchema.properties[part] : undefined;
    if (!nextSchema && currentSchema.allOf) {
      for (const condition of currentSchema.allOf) {
        const branch = matchesIfCondition(condition.if, currState) ? condition.then : condition.else;
        if (branch?.properties?.[part]) {
          nextSchema = branch.properties[part];
          break;
        }
      }
    }
    currentSchema = nextSchema;
    currState = currState ? currState[part] : undefined;
  }
  return false;
};

/**
 * Recursively prunes an object schema node to only include properties
 * that match or are prefixes of active property keys.
 */
export const pruneSchemaNode = (schemaNode: any, activeKeys: string[]): any => {
  if (!schemaNode || typeof schemaNode !== "object") {
    return schemaNode;
  }

  if (!schemaNode.properties || typeof schemaNode.properties !== "object") {
    const result = { ...schemaNode };
    delete result.additionalProperties;
    delete result.unevaluatedProperties;
    return result;
  }

  const prunedProperties: Record<string, any> = Object.create(null);
  const prunedRequired: string[] = [];
  const activeKeySet = new Set(activeKeys);
  const matchingSubKeysByProperty = new Map<string, string[]>();

  for (const activeKey of activeKeys) {
    const separatorIndex = activeKey.indexOf(".");
    if (separatorIndex === -1) continue;

    const propName = activeKey.slice(0, separatorIndex);
    const subKey = activeKey.slice(separatorIndex + 1);
    const matchingSubKeys = matchingSubKeysByProperty.get(propName) ?? [];
    matchingSubKeys.push(subKey);
    matchingSubKeysByProperty.set(propName, matchingSubKeys);
  }

  for (const [propName, propSchema] of Object.entries(schemaNode.properties)) {
    if (partGuard(propName)) continue;

    const exactMatch = activeKeySet.has(propName);
    const matchingSubKeys = matchingSubKeysByProperty.get(propName) ?? [];

    if (exactMatch || matchingSubKeys.length > 0) {
      if (
        matchingSubKeys.length > 0 &&
        propSchema &&
        typeof propSchema === "object" &&
        (propSchema as any).items?.properties
      ) {
        const itemKeys = matchingSubKeys.filter((key) => /^\d+\./.test(key)).map((key) => key.replace(/^\d+\./, ""));
        prunedProperties[propName] = {
          ...(propSchema as any),
          items: pruneSchemaNode((propSchema as any).items, itemKeys),
        };
      } else if (
        matchingSubKeys.length > 0 &&
        propSchema &&
        typeof propSchema === "object" &&
        (propSchema as any).properties
      ) {
        prunedProperties[propName] = pruneSchemaNode(propSchema, matchingSubKeys);
      } else {
        prunedProperties[propName] = { ...(propSchema as any) };
      }

      if (Array.isArray(schemaNode.required) && schemaNode.required.includes(propName)) {
        prunedRequired.push(propName);
      }
    }
  }

  const result: any = {
    ...schemaNode,
    properties: prunedProperties,
  };
  delete result.additionalProperties;
  delete result.unevaluatedProperties;

  if (prunedRequired.length > 0) {
    result.required = prunedRequired;
  } else {
    delete result.required;
  }

  return result;
};

// Utility to build a reduced schema with only given keys, recursively pruning object schemas
export const buildReducedSchema = (fullSchema: any, keys: string[]): any => {
  if (!fullSchema || !fullSchema.properties) return null;
  const reducedSchema = pruneSchemaNode(fullSchema, keys);
  delete reducedSchema.id;
  return reducedSchema;
};

// Utility to collect direct property keys referenced inside conditional schemas
export const collectConditionalKeys = (entry: any): string[] => {
  const keys: string[] = [];
  if (!entry) return keys;
  const collect = (schemaPart: any) => {
    if (!schemaPart) return;
    // collect any property names declared under a properties block
    if (schemaPart.properties) {
      keys.push(...Object.keys(schemaPart.properties));
    }
    // also collect any property names declared as required (common pattern where
    // a conditional only sets then.required / else.required without redefining
    // the property's schema under then/else.properties)
    if (Array.isArray(schemaPart.required)) {
      keys.push(...schemaPart.required.filter((r: unknown): r is string => typeof r === "string"));
    }
  };
  collect(entry.if);
  return [...new Set(keys)];
};

// Keep only the new properties inside a conditional branch so unchanged properties are not offered for review.
const pruneConditionalBranch = (branch: any, newTopKeys: Set<string>): any => {
  if (!branch || typeof branch !== "object") return branch;
  const pruned: any = { ...branch };
  if (branch.properties) {
    pruned.properties = Object.fromEntries(Object.entries(branch.properties).filter(([key]) => newTopKeys.has(key)));
  }
  if (Array.isArray(branch.required)) {
    pruned.required = branch.required.filter((key: unknown) => typeof key === "string" && newTopKeys.has(key));
    if (pruned.required.length === 0) delete pruned.required;
  }
  return pruned;
};

const pruneConditionalEntry = (entry: any, newTopKeys: Set<string>): any => {
  const pruned: any = { ...entry };
  if (entry.then) pruned.then = pruneConditionalBranch(entry.then, newTopKeys);
  if (entry.else) pruned.else = pruneConditionalBranch(entry.else, newTopKeys);
  return pruned;
};

// Extract conditional blocks that reference any of the new properties.
export const extractConditionalBlocks = (schema: any, newKeys: string[]) => {
  const conditionalEntries: any[] = [];
  if (!schema) return { allOf: [] };
  const allOf = schema.allOf || [];
  // precompute top-level names for the new keys
  const newTopKeys = new Set(newKeys.map((nk) => (typeof nk === "string" ? nk.split(".")[0] : nk)));
  allOf.forEach((entry: any) => {
    if (entry && entry.if) {
      const conditionalKeys = collectConditionalKeys(entry);
      const conditionalTopKeys = conditionalKeys.map((k) => (typeof k === "string" ? k.split(".")[0] : k));
      // include entry if any top-level conditional key matches a top-level new key
      // also include entries whose then/else branches introduce or require a new property
      const branchKeys = [entry.then, entry.else].flatMap((branch: any) => [
        ...Object.keys(branch?.properties ?? {}),
        ...(Array.isArray(branch?.required) ? branch.required : []),
      ]);
      const branchTopKeys = branchKeys.map((k) => (typeof k === "string" ? k.split(".")[0] : k));
      if ([...conditionalTopKeys, ...branchTopKeys].some((ck) => newTopKeys.has(ck))) {
        conditionalEntries.push(pruneConditionalEntry(entry, newTopKeys));
      }
    }
  });
  return { allOf: conditionalEntries };
};

// Helper to extract all property keys from template properties and allOf conditionals
export const getAllPropertyKeysFromTemplate = (template: any, data: any = undefined): string[] => {
  if (!template) return [];
  return [...new Set(getAllPropertyKeysFromSchemaNode(template, "", data))];
};

// Include properties from branches controlled by any of the supplied keys so a selector change can activate them.
export const getConditionalPropertyKeysForTriggers = (template: any, triggerKeys: string[]): string[] => {
  if (!template?.allOf || triggerKeys.length === 0) return [];

  const triggerTopKeys = new Set(triggerKeys.map((key) => key.split(".")[0]));
  const dependentKeys: string[] = [];

  template.allOf.forEach((condition: any) => {
    const conditionalKeys = collectConditionalKeys(condition);
    if (!conditionalKeys.some((key) => triggerTopKeys.has(key.split(".")[0]))) return;

    if (condition.then?.properties) {
      dependentKeys.push(...getAllPropertyKeys(condition.then.properties));
    }
    if (Array.isArray(condition.then?.required)) {
      dependentKeys.push(...condition.then.required);
    }
    if (condition.else?.properties) {
      dependentKeys.push(...getAllPropertyKeys(condition.else.properties));
    }
    if (Array.isArray(condition.else?.required)) {
      dependentKeys.push(...condition.else.required);
    }
  });

  return [...new Set(dependentKeys)];
};

// Helper to extract top-level keys (matching backend removal checks)
export const getTopLevelKeysFromTemplate = (template: any): string[] => {
  if (!template) return [];
  let keys = Object.keys(template.properties || {}).filter((k) => !partGuard(k));
  if (template.allOf) {
    template.allOf.forEach((condition: any) => {
      if (condition.then && condition.then.properties) {
        keys = keys.concat(Object.keys(condition.then.properties).filter((k) => !partGuard(k)));
      }
      if (condition.else && condition.else.properties) {
        keys = keys.concat(Object.keys(condition.else.properties).filter((k) => !partGuard(k)));
      }
    });
  }
  return [...new Set(keys)];
};

// Helper to determine if a property key is defined on an active branch of the template for the given state
export const isKeyActiveInTemplate = (template: any, path: string, state: any): boolean => {
  const find = (schema: any, parts: string[], currentState: any): boolean => {
    if (!schema || parts.length === 0) return false;
    const [part, ...remainingParts] = parts;
    if (!partGuard(part) && !/^\d+$/.test(part) && schema.properties?.[part]) {
      return remainingParts.length === 0 || find(schema.properties[part], remainingParts, currentState?.[part]);
    }
    if (/^\d+$/.test(part) && schema.items) return find(schema.items, remainingParts, currentState?.[Number(part)]);
    for (const condition of schema.allOf ?? []) {
      const branch = matchesIfCondition(condition?.if, currentState) ? condition?.then : condition?.else;
      if (find(branch, parts, currentState)) return true;
    }
    return false;
  };
  return find(template, path.split("."), state);
};
