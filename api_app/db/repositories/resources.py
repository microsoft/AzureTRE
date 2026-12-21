import copy
import re
import semantic_version
from datetime import datetime, UTC
from typing import Any, Dict, Optional, Tuple, List

from azure.core import MatchConditions
from azure.cosmos.exceptions import CosmosAccessConditionFailedError, CosmosResourceNotFoundError
from resources.strings import RESOURCE_ACTION_INSTALL, REDACTED_SENSITIVE_VALUE
from core import config
from db.errors import (
    VersionDowngradeDenied,
    EntityDoesNotExist,
    MajorVersionUpdateDenied,
    TargetTemplateVersionDoesNotExist,
    UserNotAuthorizedToUseTemplate,
)
from db.repositories.resources_history import ResourceHistoryRepository
from db.repositories.base import BaseRepository
from db.repositories.resource_templates import ResourceTemplateRepository
from jsonschema import Draft7Validator, Draft202012Validator, ValidationError, validate
from jsonschema.validators import extend, validator_for
from models.domain.authentication import User
from models.domain.resource import Resource, ResourceType
from models.domain.resource_template import ResourceTemplate
from models.domain.shared_service import SharedService
from models.domain.operation import Status
from models.domain.user_resource import UserResource
from models.domain.workspace import Workspace
from models.domain.workspace_service import WorkspaceService
from models.schemas.resource import ResourcePatch
from pydantic import UUID4, TypeAdapter
from services.logging import logger


# Keep Draft 7 keyword semantics while enforcing TRE's restriction on extra fields.
Draft7TREValidator = extend(
    Draft7Validator, {"unevaluatedProperties": Draft202012Validator.VALIDATORS["unevaluatedProperties"]}
)


def local_definition(root: dict, ref: str) -> Any:
    """Return the part of root that a local reference such as #/$defs/label points to, or None."""
    if not ref.startswith("#/"):
        return None
    part = root
    for key in ref[2:].split("/"):
        key = key.replace("~1", "/").replace("~0", "~")
        if not isinstance(part, dict) or key not in part:
            return None
        part = part[key]
    return part


def inline_local_refs(node: Any, root: dict, chain: tuple = ()) -> Any:
    """Return node with local references inlined; a reference back into its own chain is left unresolved."""
    if isinstance(node, list):
        return [inline_local_refs(item, root, chain) for item in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        target = local_definition(root, ref)
        if ref in chain or not isinstance(target, dict):
            return node
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        return inline_local_refs({**target, **siblings}, root, chain + (ref,))
    return {k: inline_local_refs(v, root, chain) for k, v in node.items()}


def declares_sensitive(schema: Any, root: dict, refs: set) -> bool:
    """Return True if schema, a part of it or a definition that it references has sensitive set to true."""
    if isinstance(schema, list):
        return any(declares_sensitive(item, root, refs) for item in schema)
    if not isinstance(schema, dict):
        return False
    if schema.get("sensitive") is True:
        return True
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref not in refs:
        refs.add(ref)
        if declares_sensitive(local_definition(root, ref), root, refs):
            return True
    return any(declares_sensitive(value, root, refs) for key, value in schema.items() if key != "if")


def sensitive_schema(schema: Any, root: Optional[dict] = None, refs: tuple = ()) -> dict:
    """Return the schema paths to the sensitive properties of a template, or of a part of a template.

    Each node is a dict with only the keys that lead to a sensitive value, so an empty dict means that the schema has
    no sensitive property:
    - "sensitive": True for a sensitive value.
    - "properties": the node of each key that properties names.
    - "patternProperties": the node of the keys that match each pattern.
    - "additionalProperties": a list of nodes for the other keys. Each node has the names and the patterns of its own
      schema, because additionalProperties applies only to the keys that its own schema does not name.
      unevaluatedProperties uses the same rule, so it can mask a key that a branch evaluates.
    - "prefixItems": the node of each list item by its index.
    - "items": the node of all list items. A sensitive flag under contains applies to each item. If the same schema
      has prefixItems, the node of items or unevaluatedItems goes in "itemsAfter".
    - "itemsAfter": a list of nodes for the items after the prefixItems of their own schema, each with its start.

    The allOf, anyOf, oneOf, then, else, dependentSchemas and dependencies keywords and a local $ref at one place in
    the schema describe the same place in the data. So the nodes of all declarations at that place merge, and a
    declaration without the flag does not remove it. The if conditions and the pipeline do not count. Root is the
    template that a $ref points into, and refs are the references on the current path.
    """
    node = {}
    if not isinstance(schema, dict):
        return node
    root = schema if root is None else root
    if schema.get("sensitive") is True:
        node["sensitive"] = True
    for keyword in ("properties", "patternProperties"):
        for name, declaration in (schema.get(keyword) or {}).items():
            child = sensitive_schema(declaration, root, refs)
            if child:
                merge_sensitive_schema(node.setdefault(keyword, {}).setdefault(name, {}), child)
    names = list(schema.get("properties") or {})
    patterns = list(schema.get("patternProperties") or {})
    for keyword in ("additionalProperties", "unevaluatedProperties"):
        other_keys = sensitive_schema(schema.get(keyword), root, refs)
        if other_keys:
            node.setdefault("additionalProperties", []).append(
                {"names": names, "patterns": patterns, "node": other_keys}
            )
    prefix = schema.get("prefixItems") or []
    for index, declaration in enumerate(prefix):
        child = sensitive_schema(declaration, root, refs)
        if child:
            prefix_nodes = node.setdefault("prefixItems", [])
            prefix_nodes.extend({} for _ in range(index + 1 - len(prefix_nodes)))
            merge_sensitive_schema(prefix_nodes[index], child)
    for keyword in ("items", "unevaluatedItems"):
        items = sensitive_schema(schema.get(keyword), root, refs)
        if items and prefix:
            node.setdefault("itemsAfter", []).append({"start": len(prefix), "node": items})
        elif items:
            merge_sensitive_schema(node.setdefault("items", {}), items)
    contains = sensitive_schema(schema.get("contains"), root, refs)
    if contains:
        merge_sensitive_schema(node.setdefault("items", {}), contains)
    branches = [schema.get("then"), schema.get("else")]
    for keyword in ("allOf", "anyOf", "oneOf"):
        branches.extend(schema.get(keyword) or [])
    for keyword in ("dependentSchemas", "dependencies"):
        branches.extend((schema.get(keyword) or {}).values())
    for branch in branches:
        merge_sensitive_schema(node, sensitive_schema(branch, root, refs))
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref not in refs:
        merge_sensitive_schema(node, sensitive_schema(local_definition(root, ref), root, refs + (ref,)))
    elif isinstance(ref, str) and declares_sensitive(local_definition(root, ref), root, {ref}):
        # A recursive reference has no last path. If its definition has a sensitive value, the whole value is sensitive.
        node["sensitive"] = True
    return node


def merge_sensitive_schema(target: dict, source: dict):
    if source.get("sensitive"):
        target["sensitive"] = True
    for keyword in ("properties", "patternProperties"):
        for name, child in source.get(keyword, {}).items():
            merge_sensitive_schema(target.setdefault(keyword, {}).setdefault(name, {}), child)
    target_prefix = target.setdefault("prefixItems", []) if "prefixItems" in source else None
    for index, child in enumerate(source.get("prefixItems", [])):
        target_prefix.extend({} for _ in range(index + 1 - len(target_prefix)))
        merge_sensitive_schema(target_prefix[index], child)
    if "items" in source:
        merge_sensitive_schema(target.setdefault("items", {}), source["items"])
    for keyword in ("additionalProperties", "itemsAfter"):
        if keyword in source:
            target.setdefault(keyword, []).extend(source[keyword])


def matches(pattern: str, key: str) -> bool:
    """Return True if key matches the pattern, as the jsonschema validator matches it. A pattern that Python cannot
    read matches each key, so that no sensitive value stays unmasked."""
    try:
        return re.search(pattern, key) is not None
    except re.error:
        return True


def node_for_key(node: dict, key: str) -> dict:
    """Return the merged node of the declarations that apply to one key of an object."""
    child = {}
    if key in node.get("properties", {}):
        merge_sensitive_schema(child, node["properties"][key])
    for pattern, pattern_node in node.get("patternProperties", {}).items():
        if matches(pattern, key):
            merge_sensitive_schema(child, pattern_node)
    for additional in node.get("additionalProperties", []):
        if key not in additional["names"] and not any(matches(pattern, key) for pattern in additional["patterns"]):
            merge_sensitive_schema(child, additional["node"])
    return child


def node_for_index(node: dict, index: int) -> dict:
    """Return the merged node of the declarations that apply to one list item."""
    child = {}
    prefix = node.get("prefixItems", [])
    if index < len(prefix):
        merge_sensitive_schema(child, prefix[index])
    merge_sensitive_schema(child, node.get("items", {}))
    for after in node.get("itemsAfter", []):
        if index >= after["start"]:
            merge_sensitive_schema(child, after["node"])
    return child


def sensitive_values(properties: Dict[str, Any], template: ResourceTemplate) -> List[Tuple[tuple, Any]]:
    """Return the path and the value of each sensitive value in properties.

    A path is a tuple of keys and list indexes. A value is sensitive if the template declares it as sensitive at the
    same schema path, also in a nested object or in an array item. A key with the same name at a different path is
    not sensitive. The install, the update and the migration all use this function, so they mask the same values.
    """
    found = []

    def collect(value: Any, node: dict, path: tuple):
        if node.get("sensitive"):
            found.append((path, value))
        elif isinstance(value, dict):
            for key, item in value.items():
                child = node_for_key(node, key)
                if child:
                    collect(item, child, path + (key,))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                child = node_for_index(node, index)
                if child:
                    collect(item, child, path + (index,))

    node = sensitive_schema(template.model_dump())
    if node.get("sensitive"):
        # A branch at the top level can have the flag. The properties must stay an object, so each property is masked.
        node = {"properties": {key: {"sensitive": True} for key in properties}}
    collect(properties, node, ())
    return found


def mask_sensitive_properties(properties: Dict[str, Any], template: ResourceTemplate) -> dict:
    masked = copy.deepcopy(properties)
    for path, _ in sensitive_values(masked, template):
        parent = masked
        for part in path[:-1]:
            parent = parent[part]
        parent[path[-1]] = REDACTED_SENSITIVE_VALUE
    return masked


def restore_sensitive_values(properties: dict, source: dict) -> dict:
    """Return a copy of properties with the real value from source in place of each placeholder.

    Two lists of the same length pair their items by index. A list with a different length keeps its placeholders,
    because its items can be different items. A null in source is a real value. Only a key that source does not have
    keeps its placeholder.
    """
    missing = object()

    def restore(value: Any, original: Any) -> Any:
        if isinstance(value, dict) and isinstance(original, dict):
            return {key: restore(item, original.get(key, missing)) for key, item in value.items()}
        if isinstance(value, list) and isinstance(original, list) and len(value) == len(original):
            return [restore(item, original_item) for item, original_item in zip(value, original)]
        if value == REDACTED_SENSITIVE_VALUE and original is not missing and original != REDACTED_SENSITIVE_VALUE:
            return copy.deepcopy(original)
        return copy.deepcopy(value)

    return restore(properties, source)


def masked_property_paths(properties: dict, template: ResourceTemplate) -> List[str]:
    """Return a JSON pointer for each sensitive value in properties that is not the placeholder."""
    return [
        "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in ("properties",) + path)
        for path, value in sensitive_values(properties, template)
        if value != REDACTED_SENSITIVE_VALUE
    ]


class ResourceRepository(BaseRepository):
    @classmethod
    async def create(cls):
        cls = ResourceRepository()
        await super().create(config.STATE_STORE_RESOURCES_CONTAINER)
        return cls

    def _active_resources_by_type_query(self, resource_type: ResourceType):
        query = "SELECT * FROM c WHERE c.deploymentStatus != @deletedStatus AND c.resourceType = @resourceType"
        parameters = [
            {"name": "@deletedStatus", "value": Status.Deleted},
            {"name": "@resourceType", "value": resource_type},
        ]
        return query, parameters

    def _active_resources_by_id_query(self, resource_id: str):
        query = "SELECT * FROM c WHERE c.deploymentStatus != @deletedStatus AND c.id = @resourceId"
        parameters = [
            {"name": "@deletedStatus", "value": Status.Deleted},
            {"name": "@resourceId", "value": resource_id},
        ]
        return query, parameters

    @staticmethod
    def _normalize_template_schema(resource_template: dict) -> dict:
        normalized_template = copy.deepcopy(resource_template)
        normalized_template.pop("id", None)

        def normalize_node(node, is_root=False):
            if isinstance(node, dict):
                schema_id = node.get("$id")
                if not is_root and isinstance(schema_id, str) and schema_id.partition("#")[2]:
                    node.pop("$id", None)

                if node.get("const", object()) is None:
                    schema_type = node.get("type")
                    type_allows_null = (
                        schema_type is None
                        or schema_type == "null"
                        or (isinstance(schema_type, list) and "null" in schema_type)
                    )
                    enum_values = node.get("enum")
                    enum_allows_null = not isinstance(enum_values, list) or None in enum_values

                    if not type_allows_null or not enum_allows_null:
                        node.pop("const", None)

                for value in node.values():
                    normalize_node(value)
            elif isinstance(node, list):
                for value in node:
                    normalize_node(value)

        normalize_node(normalized_template, is_root=True)
        return normalized_template

    @staticmethod
    def _validate_resource_parameters(resource_input, resource_template):
        normalized_template = ResourceRepository._normalize_template_schema(resource_template)
        validator_class = validator_for(normalized_template)
        if validator_class is Draft7Validator:
            validator_class = Draft7TREValidator
        validate(instance=resource_input["properties"], schema=normalized_template, cls=validator_class)

    async def _get_enriched_template(
        self, template_name: str, resource_type: ResourceType, parent_template_name: str = ""
    ) -> dict:
        template_repo = await ResourceTemplateRepository.create()
        template = await template_repo.get_current_template(template_name, resource_type, parent_template_name)
        return template_repo.enrich_template(template)

    @staticmethod
    def get_resource_base_spec_params():
        return {"tre_id": config.TRE_ID}

    async def get_resource_dict_by_id(self, resource_id: UUID4) -> dict:
        try:
            resource = await self.read_item_by_id(str(resource_id))
        except CosmosResourceNotFoundError:
            raise EntityDoesNotExist
        return resource

    async def get_resource_by_id(self, resource_id: UUID4) -> Resource:
        resource = await self.get_resource_dict_by_id(resource_id)

        if resource["resourceType"] == ResourceType.SharedService:
            return TypeAdapter(SharedService).validate_python(resource)
        if resource["resourceType"] == ResourceType.Workspace:
            return TypeAdapter(Workspace).validate_python(resource)
        if resource["resourceType"] == ResourceType.WorkspaceService:
            return TypeAdapter(WorkspaceService).validate_python(resource)
        if resource["resourceType"] == ResourceType.UserResource:
            return TypeAdapter(UserResource).validate_python(resource)

        return TypeAdapter(Resource).validate_python(resource)

    async def get_active_resource_by_template_name(self, template_name: str) -> Resource:
        query = "SELECT TOP 1 * FROM c WHERE c.templateName = @templateName AND c.deploymentStatus != @deletedStatus AND c.deploymentStatus != @failedStatus"
        parameters = [
            {"name": "@templateName", "value": template_name},
            {"name": "@deletedStatus", "value": Status.Deleted},
            {"name": "@failedStatus", "value": Status.DeploymentFailed},
        ]
        resources = await self.query(query=query, parameters=parameters)
        if not resources:
            raise EntityDoesNotExist
        return TypeAdapter(Resource).validate_python(resources[0])

    async def validate_input_against_template(
        self,
        template_name: str,
        resource_input,
        resource_type: ResourceType,
        user_roles: Optional[List[str]] = None,
        parent_template_name: Optional[str] = None,
    ) -> ResourceTemplate:
        try:
            template = await self._get_enriched_template(template_name, resource_type, parent_template_name)
        except EntityDoesNotExist:
            if resource_type == ResourceType.UserResource:
                raise ValueError(
                    f'The template "{template_name}" does not exist or is not valid for the workspace service type "{parent_template_name}"'
                )
            else:
                raise ValueError(f'The template "{template_name}" does not exist')

        # If authorizedRoles is empty, template is available to all users
        if "authorizedRoles" in template and template["authorizedRoles"]:
            # If authorizedRoles is not empty, the user is required to have at least one of authorizedRoles
            if len(set(template["authorizedRoles"]).intersection(set(user_roles))) == 0:
                raise UserNotAuthorizedToUseTemplate(f"User not authorized to use template {template_name}")

        self._validate_resource_parameters(resource_input.model_dump(), template)

        return TypeAdapter(ResourceTemplate).validate_python(template)

    def _get_all_property_keys_from_template(self, resource_template: Any, prefix: str = "") -> set:
        """
        Recursively extracts all property keys (including top-level properties, nested sub-properties
        via dotted paths like 'parent.child', and conditional properties defined in 'allOf' clauses).

        Converting templates to a set of dotted property paths ensures upgrade diff calculations
        detect newly introduced nested properties and prevent existing non-updateable conditional fields
        from being misidentified as new.
        """
        if hasattr(resource_template, "dict"):
            template_dict = resource_template.model_dump()
        elif isinstance(resource_template, dict):
            template_dict = resource_template
        else:
            template_dict = {}

        if not prefix:
            template_dict = inline_local_refs(template_dict, template_dict)

        keys = set()
        properties = template_dict.get("properties", {})
        if isinstance(properties, dict):
            for k, v in properties.items():
                full_key = f"{prefix}{k}"
                keys.add(full_key)
                if isinstance(v, dict):
                    if "properties" in v:
                        keys.update(self._get_all_property_keys_from_template(v, prefix=f"{full_key}."))
                    elif "items" in v and isinstance(v["items"], dict) and "properties" in v["items"]:
                        keys.update(self._get_all_property_keys_from_template(v["items"], prefix=f"{full_key}."))

        all_of = template_dict.get("allOf")
        if all_of:
            for condition in all_of:
                if isinstance(condition, dict):
                    for clause in ["then", "else"]:
                        if clause in condition and isinstance(condition[clause], dict):
                            clause_props = condition[clause].get("properties", {})
                            if isinstance(clause_props, dict):
                                for k, v in clause_props.items():
                                    full_key = f"{prefix}{k}"
                                    keys.add(full_key)
                                    if isinstance(v, dict):
                                        if "properties" in v:
                                            keys.update(
                                                self._get_all_property_keys_from_template(v, prefix=f"{full_key}.")
                                            )
                                        elif (
                                            "items" in v and isinstance(v["items"], dict) and "properties" in v["items"]
                                        ):
                                            keys.update(
                                                self._get_all_property_keys_from_template(
                                                    v["items"], prefix=f"{full_key}."
                                                )
                                            )

        system_props = template_dict.get("system_properties")
        if isinstance(system_props, dict):
            for k in system_props:
                keys.add(f"{prefix}{k}")

        return keys

    def _get_leaf_properties(self, properties: Any, prefix: str = "") -> List[Tuple[str, Any]]:
        leaves: List[Tuple[str, Any]] = []
        if isinstance(properties, dict):
            for k, v in properties.items():
                full_key = f"{prefix}{k}"
                if isinstance(v, dict) and v:
                    leaves.extend(self._get_leaf_properties(v, prefix=f"{full_key}."))
                elif isinstance(v, list) and v:
                    for index, elem in enumerate(v):
                        if isinstance(elem, dict) and elem:
                            leaves.extend(self._get_leaf_properties(elem, prefix=f"{full_key}.{index}."))
                        else:
                            leaves.append((full_key, v))
                            break
                else:
                    leaves.append((full_key, v))
        return leaves

    def _remove_property_by_path(self, target: Any, path: str):
        if not path:
            return
        parts = path.split(".")

        def remove_recursive(current: Any, parts_left: List[str]):
            if not parts_left:
                return
            key = parts_left[0]
            if len(parts_left) == 1:
                if isinstance(current, dict) and key in current:
                    del current[key]
                elif isinstance(current, list):
                    for item in current:
                        if isinstance(item, dict) and key in item:
                            del item[key]
            else:
                if isinstance(current, dict) and key in current:
                    remove_recursive(current[key], parts_left[1:])
                elif isinstance(current, list):
                    for item in current:
                        if isinstance(item, dict) and key in item:
                            remove_recursive(item[key], parts_left[1:])

        remove_recursive(target, parts)

    def _prune_empty_containers(self, obj: Any) -> bool:
        """Recursively prune empty dict/list containers. Returns True if the container is now empty."""
        if isinstance(obj, dict):
            keys_to_delete = []
            for k, v in obj.items():
                if isinstance(v, (dict, list)):
                    if self._prune_empty_containers(v):
                        keys_to_delete.append(k)
            for k in keys_to_delete:
                del obj[k]
            return len(obj) == 0
        elif isinstance(obj, list):
            for item in obj:
                self._prune_empty_containers(item)
            # Remove empty dict elements from the list
            i = 0
            while i < len(obj):
                if isinstance(obj[i], dict) and len(obj[i]) == 0:
                    obj.pop(i)
                else:
                    i += 1
            return len(obj) == 0
        return False

    @staticmethod
    def _matches_if_condition(if_schema: dict, state: dict) -> bool:
        """Return whether state satisfies the JSON Schema condition."""
        if not isinstance(if_schema, dict):
            return False
        if not isinstance(state, dict):
            return False
        if any(key not in state for key in if_schema.get("required", [])):
            return False
        for key, cond in if_schema.get("properties", {}).items():
            if key not in state:
                # JSON Schema: an absent property satisfies `properties` unless also listed in `required`.
                continue
            if not isinstance(cond, dict):
                continue
            state_val = state.get(key)
            if "const" in cond:
                if state_val != cond["const"]:
                    return False
            elif "enum" in cond:
                if state_val not in cond["enum"]:
                    return False
            else:
                if state_val is None:
                    return False
        return True

    def _get_property_schema(self, schema: dict, path: str) -> Optional[dict]:
        """Resolve a dotted property path through properties and conditional branches at every nesting level."""
        parts = path.split(".")
        root = inline_local_refs(schema, schema)

        def candidates(node: Any, name: str):
            if not isinstance(node, dict):
                return
            properties = node.get("properties")
            if isinstance(properties, dict) and isinstance(properties.get(name), dict):
                yield properties[name]
            for condition in node.get("allOf", []):
                if not isinstance(condition, dict):
                    continue
                for clause in ("then", "else"):
                    yield from candidates(condition.get(clause), name)

        def walk(node: Any, index: int) -> Optional[dict]:
            for candidate in candidates(node, parts[index]):
                if index == len(parts) - 1:
                    if candidate:
                        return candidate
                    continue
                items = candidate.get("items")
                found = walk(items if isinstance(items, dict) else candidate, index + 1)
                if found:
                    return found
            return None

        return walk(root, 0)

    @staticmethod
    def _get_nested_value(data: Any, path: str) -> tuple[bool, Any]:
        parts = path.split(".")

        def walk(current: Any, index: int) -> tuple[bool, Any]:
            if index == len(parts):
                return True, current
            part = parts[index]
            if isinstance(current, dict):
                if part not in current:
                    return False, None
                return walk(current[part], index + 1)
            if isinstance(current, list):
                if part.isdigit():
                    item_index = int(part)
                    if item_index >= len(current):
                        return False, None
                    return walk(current[item_index], index + 1)
                values = []
                for item in current:
                    found, value = walk(item, index)
                    if found:
                        values.append(value)
                return bool(values), values
            return False, None

        return walk(data, 0)

    @staticmethod
    def _deep_merge_dicts(base: dict, patch: dict, merge_arrays: Any = True, schema_path: str = "") -> dict:
        """Merge patch into base. Arrays are replaced unless merge_arrays (a bool, or a function of the
        schema path) says that same-length arrays of objects are merged item by item."""
        result = copy.deepcopy(base)
        for key, value in patch.items():
            path = f"{schema_path}.{key}" if schema_path else key
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = ResourceRepository._deep_merge_dicts(result[key], value, merge_arrays, path)
            elif (
                (merge_arrays(path) if callable(merge_arrays) else merge_arrays)
                and isinstance(value, list)
                and isinstance(result.get(key), list)
                and len(value) == len(result[key])
                and all(isinstance(item, dict) for item in value)
                and all(isinstance(item, dict) for item in result[key])
            ):
                result[key] = [
                    ResourceRepository._deep_merge_dicts(current_item, patch_item, merge_arrays, path)
                    for current_item, patch_item in zip(result[key], value)
                ]
            else:
                result[key] = copy.deepcopy(value)
        return result

    def _is_updateable_path(self, template: dict, schema_path: str) -> bool:
        """True if the property, or any ancestor object, is marked updateable: true."""
        parts = schema_path.split(".")
        for i in range(len(parts), 0, -1):
            definition = self._get_property_schema(template, ".".join(parts[:i]))
            if definition and definition.get("updateable", False) is True:
                return True
        return False

    def _deep_dict_update(self, target: dict, patch: dict):
        for k, v in patch.items():
            if isinstance(v, dict) and isinstance(target.get(k), dict):
                self._deep_dict_update(target[k], v)
            elif (
                isinstance(v, list)
                and isinstance(target.get(k), list)
                and len(v) == len(target[k])
                and all(isinstance(item, dict) for item in v)
                and all(isinstance(item, dict) for item in target[k])
            ):
                for current_item, patch_item in zip(target[k], v):
                    self._deep_dict_update(current_item, patch_item)
            else:
                target[k] = v

    def _remove_inactive_branch_properties(self, schema: dict, state: Any):
        if not isinstance(schema, dict) or not isinstance(state, dict):
            return

        schema_properties = schema.get("properties", {})
        for condition in schema.get("allOf", []):
            if not isinstance(condition, dict) or "if" not in condition:
                continue
            matches_if = self._matches_if_condition(condition["if"], state)
            active_branch = condition.get("then", {}) if matches_if else condition.get("else", {})
            inactive_branch = condition.get("else", {}) if matches_if else condition.get("then", {})
            active_props = set((active_branch or {}).get("properties", {}).keys())
            inactive_props = set((inactive_branch or {}).get("properties", {}).keys())
            top_level_props = set(schema_properties.keys())
            for prop_key in inactive_props - active_props - top_level_props:
                state.pop(prop_key, None)

        schemas_by_property = {}
        if isinstance(schema_properties, dict):
            schemas_by_property.update(schema_properties)
        for condition in schema.get("allOf", []):
            if not isinstance(condition, dict):
                continue
            for clause in ("then", "else"):
                branch = condition.get(clause)
                if isinstance(branch, dict) and isinstance(branch.get("properties"), dict):
                    schemas_by_property.update(branch["properties"])

        for prop_key, prop_schema in schemas_by_property.items():
            if prop_key not in state or not isinstance(prop_schema, dict):
                continue
            prop_state = state[prop_key]
            if isinstance(prop_state, list) and isinstance(prop_schema.get("items"), dict):
                for item in prop_state:
                    self._remove_inactive_branch_properties(prop_schema["items"], item)
            else:
                self._remove_inactive_branch_properties(prop_schema, prop_state)

    async def patch_resource(
        self,
        resource: Resource,
        resource_patch: ResourcePatch,
        resource_template: ResourceTemplate,
        etag: str,
        resource_template_repo: ResourceTemplateRepository,
        resource_history_repo: ResourceHistoryRepository,
        user: User,
        resource_action: str,
        force_version_update: bool = False,
        allow_pipeline_properties: bool = False,
    ) -> Tuple[Resource, ResourceTemplate]:
        # A document from before the masking of updates can still have real sensitive values.
        history_resource = copy.deepcopy(resource)
        history_resource.properties = mask_sensitive_properties(resource.properties, resource_template)
        await resource_history_repo.create_resource_history_item(history_resource)
        # now update the resource props
        resource.resourceVersion = resource.resourceVersion + 1
        resource.user = user.model_dump() if hasattr(user, "model_dump") else user
        resource.updatedWhen = self.get_timestamp()

        if resource_patch.isEnabled is not None:
            resource.isEnabled = resource_patch.isEnabled

        new_template = None
        post_patch_props = None
        is_template_upgrade = False
        if resource_patch.templateVersion is not None:
            new_template = await self.validate_template_version_patch(
                resource, resource_patch, resource_template_repo, resource_template, force_version_update
            )
            is_template_upgrade = resource_template is not None and new_template.version != resource_template.version

            current_template_properties = self._get_all_property_keys_from_template(resource_template)
            enriched_current_template = resource_template_repo.enrich_template(resource_template, is_update=True)
            if isinstance(enriched_current_template, dict):
                current_template_properties.update(self._get_all_property_keys_from_template(enriched_current_template))

            enriched_target_template = resource_template_repo.enrich_template(new_template, is_update=True)
            target_properties = self._get_all_property_keys_from_template(enriched_target_template)

            removed_template_paths = {path for path in current_template_properties if path not in target_properties}

            target_property_prefixes: set[str] = set()
            for target_path in target_properties:
                target_parts = target_path.split(".")
                target_property_prefixes.update(
                    ".".join(target_parts[:index]) for index in range(1, len(target_parts) + 1)
                )

            # Remove at the highest path that is completely absent from the target template,
            # for properties that were present in the current template but absent from target template.
            existing_paths = [path for path, _ in self._get_leaf_properties(resource.properties)]
            removed_top_paths: set[str] = set()
            for path in existing_paths:
                schema_path = ".".join(part for part in path.split(".") if not part.isdigit())
                schema_parts = schema_path.split(".")
                if any(
                    ".".join(schema_parts[:index]) in removed_template_paths
                    for index in range(1, len(schema_parts) + 1)
                ):
                    # Find the shortest prefix of this path that is fully absent from the target
                    remove_at = schema_path
                    for i in range(1, len(schema_parts)):
                        prefix = ".".join(schema_parts[:i])
                        # If this prefix itself is absent from target_properties and no sub-key
                        # of it exists in target_properties, remove at this level
                        if prefix not in target_property_prefixes:
                            remove_at = prefix
                            break
                    removed_top_paths.add(remove_at)

            for path in removed_top_paths:
                self._remove_property_by_path(resource.properties, path)

            # Prune empty container ancestors of removed paths that are no longer in the target schema.
            # Do NOT call _prune_empty_containers globally — that would incorrectly remove valid empty
            # arrays/dicts (e.g. rule_collections: []) that still exist in the target schema.
            for removed_path in removed_top_paths:
                parts = removed_path.split(".")
                for depth in range(len(parts) - 1, 0, -1):
                    parent_path = ".".join(parts[:depth])
                    if parent_path in target_properties:
                        break  # Ancestor is still in target schema, stop climbing
                    # Check if this ancestor container is now empty
                    curr: Any = resource.properties
                    found = True
                    for p in parent_path.split("."):
                        if not isinstance(curr, dict) or p not in curr:
                            found = False
                            break
                        curr = curr[p]
                    if found and isinstance(curr, (dict, list)) and len(curr) == 0:
                        self._remove_property_by_path(resource.properties, parent_path)

            # After schema-based removal, also strip fields that belong exclusively to inactive
            # allOf branches in the target template (evaluated against the post-patch state).
            post_patch_props = copy.deepcopy(resource.properties)
            if resource_patch.properties:
                post_patch_props = self._deep_merge_dicts(post_patch_props, resource_patch.properties)

            self._remove_inactive_branch_properties(enriched_target_template, post_patch_props)
            resource.templateVersion = resource_patch.templateVersion

        if new_template is not None or (resource_patch.properties is not None and len(resource_patch.properties) > 0):
            await self.validate_patch(
                resource_patch,
                resource_template_repo,
                resource_template,
                resource_action,
                current_properties=resource.properties,
                target_template=new_template,
                candidate_properties=post_patch_props if is_template_upgrade else None,
                allow_pipeline_properties=allow_pipeline_properties,
            )

            # if we're here then we're valid - update the props + persist if present
            if resource_patch.properties is not None and len(resource_patch.properties) > 0:
                if is_template_upgrade:
                    resource.properties = post_patch_props
                else:
                    # Build the state exactly as validated: protected arrays merge item by item, others are replaced.
                    enriched = resource_template_repo.enrich_template(resource_template, is_update=True)
                    merged = self._deep_merge_dicts(
                        resource.properties,
                        resource_patch.properties,
                        merge_arrays=lambda path: not self._is_updateable_path(enriched, path),
                    )
                    self._remove_inactive_branch_properties(enriched, merged)
                    resource.properties = merged

        target_template = new_template if new_template is not None else resource_template
        # Cosmos DB keeps sensitive values as a placeholder, as at the install. The returned resource keeps the
        # real values, because the caller builds the request message from it. The stored document has the target
        # version, so the template of that version decides which values are sensitive.
        masked_resource = copy.deepcopy(resource)
        masked_resource.properties = mask_sensitive_properties(resource.properties, target_template)
        await self.update_item_with_etag(masked_resource, etag)
        return resource, target_template

    async def mask_stored_sensitive_values(
        self, resource_template_repo: ResourceTemplateRepository, resource_history_repo: ResourceHistoryRepository
    ) -> Tuple[int, int]:
        """Replace each real sensitive value that an earlier update stored with the placeholder.

        Returns the number of resource documents and history items that changed. A second run changes nothing.
        """
        # Only resources of a template with a sensitive property, in any of its versions, can have such a value.
        names_with_sensitive_values = {
            template["name"]
            for template in await resource_template_repo.query(query="SELECT * FROM c")
            if sensitive_schema(template)
        }
        resources = {resource["id"]: resource for resource in await self.query(query="SELECT * FROM c")}
        templates = {}

        async def template_for(resource: dict, version: str) -> Optional[ResourceTemplate]:
            resource_type = ResourceType(resource["resourceType"])
            parent_service_name = None
            if resource_type == ResourceType.UserResource:
                parent = resources.get(resource.get("parentWorkspaceServiceId"))
                if parent is None:
                    logger.warning(f"No parent workspace service for user resource {resource['id']}")
                    return None
                parent_service_name = parent["templateName"]
            key = (resource["templateName"], version, resource_type, parent_service_name)
            if key not in templates:
                try:
                    templates[key] = await resource_template_repo.get_template_by_name_and_version(*key)
                except EntityDoesNotExist:
                    logger.warning(
                        f"No template {resource['templateName']} {version} to mask resource {resource['id']}"
                    )
                    templates[key] = None
            return templates[key]

        async def mask(resource: dict, item: dict, container, partition_key: str) -> bool:
            """Replace each real sensitive value of item, which is the resource or one of its history items.

            Each patch request has the etag of the document that gave its paths. If another request changed the
            document after that read, Cosmos DB refuses the patch. Then the migration reads the document again, gets
            the template of its version and finds the paths again. After 3 refusals, the next run masks the document.
            """
            changed = False
            for _ in range(3):
                template = await template_for(resource, item.get("templateVersion") or resource["templateVersion"])
                if template is None:
                    return changed
                paths = masked_property_paths(item.get("properties") or {}, template)
                try:
                    # Cosmos DB accepts at most 10 operations in one patch request. The patched document has the etag
                    # for the next request.
                    for start in range(0, len(paths), 10):
                        item = await container.patch_item(
                            item=item["id"],
                            partition_key=partition_key,
                            patch_operations=[
                                {"op": "set", "path": path, "value": REDACTED_SENSITIVE_VALUE}
                                for path in paths[start : start + 10]
                            ],
                            etag=item["_etag"],
                            match_condition=MatchConditions.IfNotModified,
                        )
                        changed = True
                    return changed
                except CosmosAccessConditionFailedError:
                    item = await container.read_item(item=item["id"], partition_key=partition_key)
            logger.warning(
                f"Document {item['id']} changed during each attempt to mask it. The next migration masks it."
            )
            return changed

        changed_resources = 0
        changed_history_items = 0
        for resource in resources.values():
            if resource["templateName"] not in names_with_sensitive_values:
                continue
            changed_resources += await mask(resource, resource, self.container, resource["id"])

            history_items = await resource_history_repo.query(
                query="SELECT * FROM c WHERE c.resourceId = @resourceId",
                parameters=[{"name": "@resourceId", "value": resource["id"]}],
            )
            for item in history_items:
                changed_history_items += await mask(resource, item, resource_history_repo.container, item["resourceId"])

        return changed_resources, changed_history_items

    async def get_resource_dependency_list(self, resource: Resource) -> List:
        # Get the parent resource path and id
        parent_resource_path = resource.resourcePath
        dependent_resources_list = []

        # Get all related resources
        related_resources_query = (
            "SELECT * FROM c WHERE CONTAINS(c.resourcePath, @resourcePath) AND c.deploymentStatus != @deletedStatus"
        )
        parameters = [
            {"name": "@resourcePath", "value": parent_resource_path},
            {"name": "@deletedStatus", "value": Status.Deleted},
        ]
        related_resources = await self.query(query=related_resources_query, parameters=parameters)
        for resource in related_resources:
            resource_path = resource["resourcePath"]
            resource_level = resource_path.count("/")
            dependent_resources_list.append((resource, resource_level))
        # Sort resources list
        sorted_list = sorted(dependent_resources_list, key=lambda x: x[1], reverse=True)
        return [resource[0] for resource in sorted_list]

    async def validate_template_version_patch(
        self,
        resource: Resource,
        resource_patch: ResourcePatch,
        resource_template_repo: ResourceTemplateRepository,
        resource_template: ResourceTemplate,
        force_version_update: bool = False,
    ) -> ResourceTemplate:
        """Return the template of the target version."""
        parent_service_template_name = None
        if resource.resourceType == ResourceType.UserResource:
            try:
                resource_repo = await ResourceRepository.create()
                parent_service = await resource_repo.get_resource_by_id(resource.parentWorkspaceServiceId)
                parent_service_template_name = parent_service.templateName
            except EntityDoesNotExist:
                raise ValueError(f"Parent workspace service {resource.parentWorkspaceServiceId} not found")

        # validate Major upgrade
        try:
            desired_version = semantic_version.Version(resource_patch.templateVersion)
            current_version = semantic_version.Version(resource.templateVersion)
        except ValueError:
            raise ValidationError(
                f"Attempt to upgrade from {resource.templateVersion} to {resource_patch.templateVersion} denied. Invalid version format."
            )

        if not force_version_update:
            if desired_version.major > current_version.major:
                raise MajorVersionUpdateDenied(
                    f"Attempt to upgrade from {current_version} to {desired_version} denied. major version upgrade is not allowed."
                )
            elif desired_version < current_version:
                raise VersionDowngradeDenied(
                    f"Attempt to downgrade from {current_version} to {desired_version} denied. version downgrade is not allowed."
                )

        # validate if target template with desired version is registered
        try:
            return await resource_template_repo.get_template_by_name_and_version(
                resource.templateName,
                resource_patch.templateVersion,
                resource_template.resourceType,
                parent_service_template_name,
            )
        except EntityDoesNotExist:
            raise TargetTemplateVersionDoesNotExist(
                f"Template '{resource_template.name}' not found for resource type '{resource_template.resourceType}' with target template version '{resource_patch.templateVersion}'"
            )

    def _get_pipeline_properties(self, enriched_template, action: str = "upgrade") -> set[str]:
        properties = set()
        pipeline = enriched_template.get("pipeline")
        if pipeline and action in pipeline and pipeline[action]:
            for step in pipeline[action]:
                if step.get("stepId") != "main":
                    continue
                if "properties" in step and step["properties"]:
                    for prop in step["properties"]:
                        if isinstance(prop, dict) and prop.get("name"):
                            properties.add(prop["name"])
        return properties

    async def validate_patch(
        self,
        resource_patch: ResourcePatch,
        resource_template_repo: ResourceTemplateRepository,
        resource_template: ResourceTemplate,
        resource_action: str,
        current_properties: Optional[dict] = None,
        target_template: Optional[ResourceTemplate] = None,
        candidate_properties: Optional[dict] = None,
        allow_pipeline_properties: bool = False,
    ):
        # get the enriched (combined) template for the old/current template
        enriched_template = resource_template_repo.enrich_template(resource_template, is_update=True)

        # get the old template properties (including allOf and system_properties) for comparison during upgrades
        old_template_properties = self._get_all_property_keys_from_template(enriched_template)

        # get the schema for the target version if upgrade is happening
        if resource_patch.templateVersion is not None:
            # fetch the template for the target version if not already provided
            if not target_template:
                parent_service_name = None
                if resource_template.resourceType == ResourceType.UserResource:
                    parent_service_name = getattr(resource_template, "parentWorkspaceService", None)

                target_template = await resource_template_repo.get_template_by_name_and_version(
                    resource_template.name,
                    resource_patch.templateVersion,
                    resource_template.resourceType,
                    parent_service_name=parent_service_name,
                )
            enriched_template = resource_template_repo.enrich_template(target_template, is_update=True)

        is_upgrade = (
            resource_patch.templateVersion is not None and resource_patch.templateVersion != resource_template.version
        )
        action_phase = "upgrade" if is_upgrade else (resource_action if resource_action else "install")
        pipeline_properties = self._get_pipeline_properties(enriched_template, action=action_phase)

        def has_updateable_parent(path: str) -> bool:
            parts = path.split(".")
            return len(parts) > 1 and self._is_updateable_path(enriched_template, ".".join(parts[:-1]))

        target_template_properties = self._get_all_property_keys_from_template(enriched_template)

        valid_current_properties = {}
        if current_properties:
            for k, v in current_properties.items():
                if any(prop_key == k or prop_key.startswith(f"{k}.") for prop_key in target_template_properties):
                    valid_current_properties[k] = copy.deepcopy(v)

        if candidate_properties is not None:
            # The caller has already built the pruned post-patch state that will be saved.
            merged_properties = {
                k: copy.deepcopy(v)
                for k, v in candidate_properties.items()
                if any(prop_key == k or prop_key.startswith(f"{k}.") for prop_key in target_template_properties)
            }
        elif current_properties is not None:
            merged_properties = self._deep_merge_dicts(
                valid_current_properties,
                resource_patch.properties or {},
                merge_arrays=True
                if is_upgrade
                else (lambda path: not self._is_updateable_path(enriched_template, path)),
            )
            if not is_upgrade:
                self._remove_inactive_branch_properties(enriched_template, merged_properties)
        else:
            merged_properties = resource_patch.properties or {}

        def is_property_required_in_target(template_schema: dict, path: str, state: dict) -> bool:
            if not template_schema or not isinstance(template_schema, dict):
                return False

            parts = path.split(".")
            curr_schema = template_schema
            curr_state = state or {}

            for i, part in enumerate(parts):
                if not isinstance(curr_schema, dict):
                    return False

                if part.isdigit():
                    if not isinstance(curr_schema.get("items"), dict):
                        return False
                    curr_schema = curr_schema["items"]
                    if isinstance(curr_state, list) and int(part) < len(curr_state):
                        curr_state = curr_state[int(part)]
                    else:
                        curr_state = {}
                    continue

                is_part_required = False
                if "required" in curr_schema and isinstance(curr_schema["required"], list):
                    if part in curr_schema["required"]:
                        is_part_required = True

                if "allOf" in curr_schema and isinstance(curr_schema["allOf"], list):
                    for condition in curr_schema["allOf"]:
                        if isinstance(condition, dict):
                            if_cond = condition.get("if")
                            matches_if = self._matches_if_condition(if_cond, curr_state) if if_cond else False
                            branch = condition.get("then") if matches_if else condition.get("else")
                            if (
                                branch
                                and isinstance(branch, dict)
                                and "required" in branch
                                and isinstance(branch["required"], list)
                            ):
                                if part in branch["required"]:
                                    is_part_required = True

                if i == len(parts) - 1:
                    return is_part_required

                is_part_present = isinstance(curr_state, dict) and part in curr_state and curr_state[part] is not None
                if not is_part_required and not is_part_present:
                    return False

                next_schema = None
                if isinstance(curr_schema.get("properties"), dict) and part in curr_schema["properties"]:
                    next_schema = curr_schema["properties"][part]
                else:
                    if "allOf" in curr_schema and isinstance(curr_schema["allOf"], list):
                        for condition in curr_schema["allOf"]:
                            if isinstance(condition, dict):
                                if_cond = condition.get("if")
                                matches_if = self._matches_if_condition(if_cond, curr_state) if if_cond else False
                                branch = condition.get("then") if matches_if else condition.get("else")
                                if (
                                    branch
                                    and isinstance(branch, dict)
                                    and isinstance(branch.get("properties"), dict)
                                    and part in branch["properties"]
                                ):
                                    next_schema = branch["properties"][part]
                                    break
                curr_schema = next_schema
                if isinstance(curr_state, dict):
                    curr_state = curr_state.get(part)
                elif isinstance(curr_state, list) and part.isdigit() and int(part) < len(curr_state):
                    curr_state = curr_state[int(part)]
                else:
                    curr_state = None

            return False

        def is_leaf_allowed(prop_path: str, prop_val: Any) -> bool:
            """
            Determines whether a patched leaf property path is permitted.
            Allowed if:
            1. Explicitly marked updateable: true in the template schema on the property itself
               OR on any of its ancestor objects (top-level or via allOf clauses).
            2. Introduced as a new property path during a template upgrade.
            3. Retains its existing value from the resource during an upgrade (data preservation of untouched fields).
            4. Absent from the persisted resource and required by the active target schema during an upgrade.

            Pipeline properties are retained and validated as part of the upgrade, but are not
            user-modifiable through a PATCH.
            """
            schema_path = ".".join(part for part in prop_path.split(".") if not part.isdigit())
            prop_def = self._get_property_schema(enriched_template, schema_path)
            # Allow if this leaf OR any ancestor object is marked updateable: true
            is_updateable = (prop_def.get("updateable", False) is True if prop_def else False) or has_updateable_parent(
                schema_path
            )
            if current_properties is not None:
                # A shorter or longer array replaces items, and their protected fields, so the container decides.
                parts = prop_path.split(".")
                for index, part in enumerate(parts):
                    if not part.isdigit():
                        continue
                    array_path = ".".join(parts[:index])
                    array_schema_path = ".".join(p for p in parts[:index] if not p.isdigit())
                    if self._is_updateable_path(enriched_template, array_schema_path):
                        continue
                    patch_array_exists, patch_array = self._get_nested_value(
                        resource_patch.properties or {}, array_path
                    )
                    current_array_exists, current_array = self._get_nested_value(current_properties, array_path)
                    if (
                        patch_array_exists
                        and current_array_exists
                        and (
                            not isinstance(patch_array, list)
                            or not isinstance(current_array, list)
                            or len(patch_array) != len(current_array)
                        )
                    ):
                        return False
            is_new_on_upgrade = (
                is_upgrade and schema_path in target_template_properties and schema_path not in old_template_properties
            )

            if is_updateable or is_new_on_upgrade or (allow_pipeline_properties and prop_path in pipeline_properties):
                return True

            if current_properties is not None and is_upgrade:
                has_existing, existing_val = self._get_nested_value(current_properties, prop_path)
                if has_existing and existing_val == prop_val:
                    return True

                if has_existing and prop_def and isinstance(prop_def.get("enum"), list):
                    if existing_val not in prop_def["enum"]:
                        return True

                if not has_existing and is_property_required_in_target(enriched_template, prop_path, merged_properties):
                    return True

            return False

        def is_all_leaves_allowed(prop_path: str, prop_val: Any) -> bool:
            if not isinstance(prop_val, dict):
                return is_leaf_allowed(prop_path, prop_val)
            leaves = self._get_leaf_properties({prop_path: prop_val})
            # Require every leaf in the provided property object to be allowed.
            for leaf_path, leaf_v in leaves:
                if not is_leaf_allowed(leaf_path, leaf_v):
                    return False
            # If there are no leaves (empty object), treat as not allowed to avoid accidental permits.
            return len(leaves) > 0

        # If updating/patching properties, ensure EVERY patched leaf property is allowed
        if resource_action != RESOURCE_ACTION_INSTALL and resource_patch.properties:
            leaf_props = self._get_leaf_properties(resource_patch.properties)
            for prop_path, prop_val in leaf_props:
                if not is_leaf_allowed(prop_path, prop_val):
                    schema_path = ".".join(part for part in prop_path.split(".") if not part.isdigit())
                    if schema_path in target_template_properties:
                        raise ValidationError(f"Property '{prop_path}' is not updateable.")
                    else:
                        raise ValidationError(f"Property '{prop_path}' is unexpected.")

        # validate the PATCH data against the target schema.
        update_template = copy.deepcopy(enriched_template)
        update_template["properties"] = {}

        all_template_props = {}
        if isinstance(enriched_template.get("properties"), dict):
            all_template_props.update(enriched_template["properties"])
        if isinstance(enriched_template.get("system_properties"), dict):
            all_template_props.update(enriched_template["system_properties"])

        for prop_name, prop in all_template_props.items():
            prop_val = resource_patch.properties.get(prop_name) if resource_patch.properties else None
            if (
                resource_action == RESOURCE_ACTION_INSTALL
                or prop.get("updateable", False) is True
                or (
                    is_upgrade
                    and (resource_patch.properties is not None and prop_name in resource_patch.properties)
                    and is_all_leaves_allowed(prop_name, prop_val)
                )
                or (allow_pipeline_properties and prop_name in pipeline_properties)
                or (current_properties is not None and prop_name in merged_properties)
            ):
                update_template["properties"][prop_name] = copy.deepcopy(prop)

        def _adjust_required(schema_node: Any, in_items: bool = False):
            # Array items are replaced as a whole, so their required fields stay enforced.
            if isinstance(schema_node, dict):
                if not in_items:
                    if not is_upgrade and resource_action != RESOURCE_ACTION_INSTALL:
                        schema_node.pop("required", None)
                    elif "required" in schema_node and isinstance(schema_node["required"], list):
                        schema_node["required"] = [r for r in schema_node["required"] if r not in pipeline_properties]
                        if not schema_node["required"]:
                            schema_node.pop("required", None)
                for key, v in schema_node.items():
                    if key == "properties" and isinstance(v, dict):
                        for property_schema in v.values():
                            _adjust_required(property_schema, in_items)
                    else:
                        _adjust_required(v, in_items or key == "items")
            elif isinstance(schema_node, list):
                for item in schema_node:
                    _adjust_required(item, in_items)

        _adjust_required(update_template)

        missing_patch = object()

        def relax_unchanged_redacted_values(schema: Any, sensitive_node: dict, value: Any, patch: Any):
            if value == REDACTED_SENSITIVE_VALUE and patch is missing_patch:
                schema.clear()
                return
            if isinstance(value, dict) and isinstance(schema, dict):
                for key, item in value.items():
                    child_schema = schema.get("properties", {}).get(key)
                    if child_schema is None:
                        continue
                    child_sensitive = node_for_key(sensitive_node, key)
                    child_patch = patch.get(key, missing_patch) if isinstance(patch, dict) else missing_patch
                    relax_unchanged_redacted_values(child_schema, child_sensitive, item, child_patch)
            elif isinstance(value, list) and isinstance(schema, dict):
                item_schema = schema.get("items")
                if isinstance(item_schema, dict):
                    for index, item in enumerate(value):
                        child_sensitive = node_for_index(sensitive_node, index)
                        child_patch = patch[index] if isinstance(patch, list) and index < len(patch) else missing_patch
                        relax_unchanged_redacted_values(item_schema, child_sensitive, item, child_patch)

        relax_unchanged_redacted_values(
            update_template,
            sensitive_schema(enriched_template),
            merged_properties,
            resource_patch.properties if resource_patch.properties is not None else {},
        )

        validation_input = resource_patch.model_dump()
        validation_input["properties"] = merged_properties

        self._validate_resource_parameters(validation_input, update_template)

    def get_timestamp(self) -> float:
        return datetime.now(UTC).timestamp()
