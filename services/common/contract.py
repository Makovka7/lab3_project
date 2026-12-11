"""Контракт-first: проверка тел запросов и ответов по схемам из OpenAPI-спецификаций (api/*.yaml).

Валидатор намеренно небольшой и поддерживает ровно то, что используется в наших спецификациях:
$ref, allOf, type, required, properties, items, enum, const, pattern, format (uuid, date-time, date),
minimum/maximum/exclusiveMinimum, minLength/maxLength, minItems/maxItems, minProperties.
"""
import pathlib
import re

import yaml

API_DIR = pathlib.Path(__file__).resolve().parents[2] / "api"
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
DT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_cache = {}


def load_spec(service_file: str) -> dict:
    if service_file not in _cache:
        with open(API_DIR / f"{service_file}.yaml", encoding="utf-8") as f:
            _cache[service_file] = yaml.safe_load(f)
    return _cache[service_file]


class Contract:
    def __init__(self, service_file: str):
        self.doc = load_spec(service_file)

    def schema(self, name: str) -> dict:
        return self.doc["components"]["schemas"][name]

    def validate(self, schema_name: str, value) -> list:
        """Возвращает список ошибок [{field, message}], пустой список - значение соответствует схеме."""
        errs = []
        self._check(self.schema(schema_name), value, "", errs)
        return errs

    def _resolve(self, ref):
        node = self.doc
        for part in ref[2:].split("/"):
            node = node[part]
        return node

    def _check(self, schema, val, path, errs):
        if "$ref" in schema:
            self._check(self._resolve(schema["$ref"]), val, path, errs)
            rest = {k: v for k, v in schema.items() if k != "$ref"}
            if rest:
                self._check(rest, val, path, errs)
            return
        for sub in schema.get("allOf", []):
            self._check(sub, val, path, errs)
        field = path or "body"
        if "const" in schema and val != schema["const"]:
            errs.append({"field": field, "message": f"ожидается значение {schema['const']}"})
        if "enum" in schema and val not in schema["enum"]:
            errs.append({"field": field, "message": "допустимые значения: " + ", ".join(map(str, schema["enum"]))})
        t = schema.get("type")
        if t:
            types = t if isinstance(t, list) else [t]
            ok = any((x == "string" and isinstance(val, str)) or (x == "integer" and isinstance(val, int) and not isinstance(val, bool))
                     or (x == "number" and isinstance(val, (int, float)) and not isinstance(val, bool)) or (x == "boolean" and isinstance(val, bool))
                     or (x == "object" and isinstance(val, dict)) or (x == "array" and isinstance(val, list)) or (x == "null" and val is None)
                     for x in types)
            if not ok:
                errs.append({"field": field, "message": "неверный тип, ожидается " + "/".join(types)})
                return
        if isinstance(val, str):
            if "pattern" in schema and not re.search(schema["pattern"], val):
                errs.append({"field": field, "message": "неверный формат значения"})
            fmt = schema.get("format")
            if (fmt == "uuid" and not UUID.match(val)) or (fmt == "date-time" and not DT.match(val)) or (fmt == "date" and not DATE.match(val)):
                errs.append({"field": field, "message": f"ожидается формат {fmt}"})
            if "minLength" in schema and len(val) < schema["minLength"]:
                errs.append({"field": field, "message": f"минимальная длина {schema['minLength']}"})
            if "maxLength" in schema and len(val) > schema["maxLength"]:
                errs.append({"field": field, "message": f"максимальная длина {schema['maxLength']}"})
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if "minimum" in schema and val < schema["minimum"]:
                errs.append({"field": field, "message": f"значение не меньше {schema['minimum']}"})
            if "maximum" in schema and val > schema["maximum"]:
                errs.append({"field": field, "message": f"значение не больше {schema['maximum']}"})
            if "exclusiveMinimum" in schema and val <= schema["exclusiveMinimum"]:
                errs.append({"field": field, "message": f"значение больше {schema['exclusiveMinimum']}"})
        if isinstance(val, dict):
            if "minProperties" in schema and len(val) < schema["minProperties"]:
                errs.append({"field": field, "message": "нужно передать хотя бы одно поле"})
            for r in schema.get("required", []):
                if r not in val:
                    errs.append({"field": f"{path}.{r}".lstrip("."), "message": "обязательное поле"})
            for k, v in val.items():
                sub = schema.get("properties", {}).get(k)
                if sub is not None:
                    self._check(sub, v, f"{path}.{k}".lstrip("."), errs)
        if isinstance(val, list):
            if "minItems" in schema and len(val) < schema["minItems"]:
                errs.append({"field": field, "message": f"минимум элементов: {schema['minItems']}"})
            if "maxItems" in schema and len(val) > schema["maxItems"]:
                errs.append({"field": field, "message": f"максимум элементов: {schema['maxItems']}"})
            if "items" in schema:
                for i, v in enumerate(val):
                    self._check(schema["items"], v, f"{path}[{i}]", errs)
