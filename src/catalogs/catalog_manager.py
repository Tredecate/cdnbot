import json
import copy

from functools import partial
from typing import Any
from pathlib import Path
from urllib.parse import unquote, urlsplit

from utils import bucket_client, settings, debug_log
from utils.config import CdnCatalogConfig, CdnCategoryConfig


class CatalogManager:
    def __init__(self, catalog_config: CdnCatalogConfig, category_configs: list[CdnCategoryConfig]):
        debug_log(f"Initializing CatalogManager for catalog type: {catalog_config.cdn_catalog_type}", 0)
        self.catalog_type: str = catalog_config.cdn_catalog_type
        self.catalog_root: str = catalog_config.cdn_catalog_root
        self.catalog_state_file: str = catalog_config.cdn_catalog_state_file
        self.catalog_html_file: str = catalog_config.cdn_catalog_html
        self.catalog_do_init_state: bool = catalog_config.cdn_catalog_do_init_state

        self.state_path = f"{self.catalog_root.strip('/')}/{self.catalog_state_file.strip('/')}"
        self.state_url = f"{settings.bucket_public_url.rstrip('/')}/{self.state_path}"

        self.html_path = f"{self.catalog_root.strip('/')}/{self.catalog_html_file.strip('/')}"
        self.html_url = f"{settings.bucket_public_url.rstrip('/')}/{self.html_path}"

        self.categories: dict[str, CdnCategoryConfig] = {
            c.cdn_category_name: c for c in category_configs
        }

        self._remote_state: dict[str, Any] | None = None
        self._local_state: dict[str, Any] | None = None

        self._initialized = False
        self.failuremode = None

        self.initialize_catalog(self.catalog_do_init_state, False)


    def is_initialized(self) -> bool:
        return self._initialized


    def get_category_names(self) -> list[str]:
        if self._local_state and self.catalog_type in self._local_state:
            return self._local_state[self.catalog_type].get("meta", {}).get("categories", [])
        return list(self.categories.keys())


    def get_category_schema(self, category: str, refresh: bool = False) -> dict[str, Any]:
        if refresh:
            self._get_state()
        cat_data = self._local_state[self.catalog_type].get(category)

        if not cat_data or cat_data.get("type") != "cdn_category":
            raise ValueError(f"Category {category} does not exist in catalog {self.catalog_type}.")
        
        return {
            "fields": cat_data.get("fields", []),
            "defaults": cat_data.get("defaults", {}),
            "root": cat_data.get("root", ""),
        }


    def get_category_items(self, category: str, refresh: bool = False) -> list[dict[str, Any]]:
        if refresh:
            self._get_state()
        
        section = self._local_state.get(self.catalog_type, {})
        cat_data = section.get(category)

        if not cat_data or cat_data.get("type") != "cdn_category":
            raise ValueError(f"Unknown category {category} in catalog {self.catalog_type}")

        return cat_data.get("items", [])


    def change_item_field(self, category: str, item_url: str, field_name: str, new_value: str):
        self._get_state()
        section = self._local_state.get(self.catalog_type, {})
        cat_data = section.get(category)

        if not cat_data or cat_data.get("type") != "cdn_category":
            raise ValueError(f"Unknown category {category} in catalog {self.catalog_type}")

        items = cat_data.get("items", [])
        item_to_update = next((item for item in items if item.get("url") == item_url), None)

        if not item_to_update:
            raise ValueError(f"Item with URL {item_url} not found in category {category}.")

        if field_name not in cat_data.get("fields", []):
            raise ValueError(f"Field {field_name} is not valid for category {category}.")

        item_to_update[field_name] = new_value
        self._update_state()
        self._update_catalog_html()


    def replace_item(self, category: str, old_item_url: str, new_item_data: dict[str, Any]):
        self._get_state()
        section = self._local_state.get(self.catalog_type, {})
        cat_data = section.get(category)

        if not cat_data or cat_data.get("type") != "cdn_category":
            raise ValueError(f"Unknown category {category} in catalog {self.catalog_type}")

        items = cat_data.get("items", [])
        item_index = next((i for i, item in enumerate(items) if item.get("url") == old_item_url), None)

        if item_index is None:
            raise ValueError(f"Item with URL {old_item_url} not found in category {category}.")

        allowed_fields = cat_data.get("fields", [])
        defaults = cat_data.get("defaults", {})

        validated_item_data = {}
        for field in allowed_fields:
            if field in new_item_data and new_item_data[field] is not None and new_item_data[field] != "":
                validated_item_data[field] = new_item_data[field]
            elif field in defaults:
                validated_item_data[field] = defaults[field]
            else:
                raise ValueError(f"Missing required field {field} for category {category}.")

        items[item_index] = validated_item_data
        self._update_state()
        self._update_catalog_html()


    def remove_from_category(self, category: str, item_url: str):
        self._get_state()
        section = self._local_state.get(self.catalog_type, {})
        cat_data = section.get(category)

        if not cat_data or cat_data.get("type") != "cdn_category":
            raise ValueError(f"Unknown category {category} in catalog {self.catalog_type}")

        items = cat_data.get("items", [])
        item_to_remove = next((item for item in items if item.get("url") == item_url), None)

        if not item_to_remove:
            raise ValueError(f"Item with URL {item_url} not found in category {category}.")

        items.remove(item_to_remove)
        self._update_state()
        self._update_catalog_html()


    def add_batch_to_category(self, batch: dict[str, list[dict[str, Any]]]):
        self._get_state()
        processed_categories = {}
        successful_additions = []

        for category, items in batch.items():
            section = self._local_state.get(self.catalog_type, {})
            cat_data = section.get(category)

            if not cat_data or cat_data.get("type") != "cdn_category":
                debug_log(f"Unknown category {category} in catalog {self.catalog_type}")
                continue

            allowed_fields = cat_data.get("fields", [])
            defaults = cat_data.get("defaults", {})
            processed_categories[category] = []

            for item in items:
                successful_additions.append(item)
                item_data = {}
                for field in allowed_fields:
                    if field in item and item[field] is not None and item[field] != "":
                        item_data[field] = item[field]
                    elif field in defaults:
                        item_data[field] = defaults[field]
                    else:
                        successful_additions.remove(item)
                        debug_log(f"Missing required field {field} for category {category}.")
                        break
                
                processed_categories[category].append(item_data)

        debug_log(f"Adding batch to categories: {processed_categories}", 2)

        self._add_media(list(processed_categories.keys()), processed_categories)
        return successful_additions


    def add_to_category(self, category: str, **kwargs: Any):
        self._get_state()
        section = self._local_state.get(self.catalog_type, {})
        cat_data = section.get(category)

        if not cat_data or cat_data.get("type") != "cdn_category":
            raise ValueError(f"Unknown category {category} in catalog {self.catalog_type}")

        allowed_fields = cat_data.get("fields", [])
        defaults = cat_data.get("defaults", {})

        item_data = {}
        for field in allowed_fields:
            if field in kwargs and kwargs[field] is not None and kwargs[field] != "":
                item_data[field] = kwargs[field]
            elif field in defaults:
                item_data[field] = defaults[field]
            else:
                raise ValueError(f"Missing required field {field} for category {category}.")

        self._add_media(category, item_data)


    def refresh_catalog(self):
        self._get_state()
        self._update_catalog_html()


    def move_media_to_category_roots(self) -> str:
        self._get_state()

        if self._local_state is None:
            raise ValueError("State is not available. Cannot move catalog media.")

        section = self._local_state.get(self.catalog_type, {})
        moved = 0
        already_in_place = 0
        skipped = 0
        failures: list[str] = []

        for category in section.get("meta", {}).get("categories", []):
            category_data = section.get(category, {})
            if category_data.get("type") != "cdn_category":
                continue

            root = category_data.get("root", "").rstrip("/")
            for item in category_data.get("items", []):
                source_url = item.get("url")
                if not source_url:
                    skipped += 1
                    continue

                try:
                    source_path = self._get_bucket_path(source_url)
                    filename = Path(source_path).name
                    if not filename:
                        raise ValueError("URL does not contain a filename")

                    destination = f"{root}/{filename}" if root else filename
                    if source_path == destination:
                        already_in_place += 1
                        continue

                    if bucket_client.file_exists(destination):
                        raise ValueError(f"destination {destination} already exists")

                    file_data = bucket_client.get_file(source_path)
                    bucket_client.upload_file(destination, file_data)
                    bucket_client.delete_file(source_path)
                    item["url"] = f"{settings.bucket_public_url.rstrip('/')}/{destination}"
                    moved += 1
                except Exception as e:
                    failures.append(f"{category}: {source_url} ({e})")

        if moved:
            self._update_state()
            self._update_catalog_html()

        result = (
            f"Moved {moved} file(s); {already_in_place} already in place; \n"
            f"{skipped} item(s) without media URLs.\n"
        )
        if failures:
            result += f" Failed {len(failures)} file(s): \n" + ";\n ".join(failures)
        return result


    @staticmethod
    def _get_bucket_path(url: str) -> str:
        public_url = urlsplit(settings.bucket_public_url)
        item_url = urlsplit(url)

        if item_url.netloc != public_url.netloc:
            raise ValueError("URL is not in the configured public bucket")

        public_prefix = public_url.path.rstrip("/").lstrip("/")
        item_path = unquote(item_url.path).lstrip("/")
        
        if public_prefix:
            if not item_path.startswith(f"{public_prefix}/"):
                raise ValueError("URL is not in the configured public bucket")
            item_path = item_path[len(public_prefix) + 1:]

        return item_path


    def initialize_catalog(self, build_initial_on_failure: bool = False, _force_rebuild: bool = False):
        try:
            try:
                self._get_state()
            except Exception as e:
                debug_log(f"Failed to fetch remote state: {e}")
                if build_initial_on_failure:
                    self._local_state = self._build_initial_state()

            if _force_rebuild:
                self._local_state = self._build_initial_state()

            if self._local_state is None:
                raise ValueError("Failed to fetch remote state and build_initial_on_failure is False.")

            self._update_state()

            for cat_name in self.get_category_names():
                setattr(self, f"add_{cat_name}", partial(self.add_to_category, cat_name))
            
            self._update_catalog_html()
            self._did_initialize()
            return True
        except Exception as e:
            self._failed_to_initialize(f"Failed to initialize catalog {self.catalog_type}: {e}.")
            return False


    def _did_initialize(self):
        debug_log(f"Catalog Manager for {self.catalog_type} initialized successfully.")
        self._initialized = True
        self.failuremode = None


    def _failed_to_initialize(self, error_message: str):
        debug_log(f"Failed to initialize {self.catalog_type} Catalog Manager: {error_message}")
        self._initialized = False
        self.failuremode = error_message


    def _add_media(self, category: str | list[str], item_data: dict[str, Any] | dict[str, list[dict[str, Any]]]):
        remote_state_bkp = copy.deepcopy(self._remote_state)

        if isinstance(category, str):
            self._local_state[self.catalog_type][category]["items"].append(item_data)
        elif isinstance(category, list):
            for cat, item_list in item_data.items():
                self._local_state[self.catalog_type][cat]["items"].extend(item_list)
        else:
            raise ValueError("Category must be a string or a list of strings.")

        try:
            self._update_state()
            self._update_catalog_html()
        except Exception as e:
            debug_log(f"Failed to update state or catalog HTML: {e}. Rolling back changes.")
            self._local_state = remote_state_bkp
            try:
                self._update_state()
                self._update_catalog_html()
            except Exception as e:
                debug_log(f"Rollback also failed: {e}")
            raise ValueError("Failed to update state or catalog HTML. Changes rolled back.")


    def _get_state(self):
        if not self.catalog_state_file:
            raise ValueError("CDN catalog state file is not configured.")

        try:
            state_data = bucket_client.get_file(self.state_path)
            self._remote_state = json.loads(state_data.decode("utf-8"))
            self._local_state = copy.deepcopy(self._remote_state)
        except Exception as e:
            debug_log(f"Failed to fetch remote state file from {self.state_path}: {e}")
            self._local_state = None
            raise ValueError("Failed to fetch remote state file.")


    def _update_state(self):
        if not self.catalog_state_file:
            raise ValueError("CDN catalog state file is not configured.")

        if self._local_state is None:
            raise ValueError("Local state is not set. Cannot update remote state.")

        try:
            bucket_client.upload_file(self.state_path, json.dumps(self._local_state, indent=4).encode("utf-8"))
            debug_log(f"Successfully updated remote state file: {self.state_path}")
        except Exception as e:
            debug_log(f"Failed to update remote state file {self.state_path}: {e}")
            raise ValueError("Failed to update remote state file.")
        
        try:
            bucket_client.purge_cache(self.state_url.split('://')[1])
        except Exception as e:
            debug_log(f"Failed to purge cache for state file {self.state_url}: {e}")

        self._get_state()


    def _build_initial_state(self) -> dict[str, Any]:
        section: dict[str, Any] = {
            "meta": {
                "type": "cdn_section",
                "root": self.catalog_root,
                "html_catalog": self.catalog_html_file,
                "categories": list(self.categories.keys()),
            }
        }

        for cat_name, cat_cfg in self.categories.items():
            section[cat_name] = {
                "type": "cdn_category",
                "root": cat_cfg.cdn_category_root,
                "html_schema": cat_cfg.cdn_category_html,
                "fields": cat_cfg.cdn_category_fields,
                "defaults": cat_cfg.cdn_category_defaults,
                "items": [],
            }

        return {self.catalog_type: section}


    def _generate_catalog_html(self, state: dict[str, Any]) -> str:
        try:
            with open(f"{Path(__file__).parent}/catalog_template.html", "r", encoding="utf-8") as f:
                template = f.read()
        except Exception as e:
            debug_log(f"Failed to read catalog template: {e}")
            raise ValueError("Failed to generate catalog HTML. No template available.")

        debug_log(f"Using catalog template: {template}", 2)
        return self._parse_state_to_html(state[self.catalog_type], template)


    def _update_catalog_html(self):
        if self._local_state is None:
            raise ValueError("State is not available. Cannot update catalog HTML.")

        html_content = self._generate_catalog_html(self._local_state)
        debug_log(f"Generated catalog HTML: {html_content}", 2)

        try:
            bucket_client.upload_file(self.html_path, html_content.encode("utf-8"))
            debug_log(f"Successfully updated catalog HTML file: {self.html_path}")
        except Exception as e:
            debug_log(f"Failed to update catalog HTML file {self.html_path}: {e}")
            raise ValueError("Failed to update catalog HTML file.")
        
        try:
            bucket_client.purge_cache(self.html_url.split('://')[1])
        except Exception as e:
            debug_log(f"Failed to purge cache for HTML file {self.html_url}: {e}")


    def _parse_state_to_html(self, state_section: dict, template: str) -> str:
        debug_log(f"Parsing state section to HTML: {state_section}", 2)
        section_meta = state_section.get("meta")
        
        if section_meta is None or section_meta.get("type", "") != "cdn_section":
            raise ValueError("State section is invalid or missing 'meta' information.")

        end_marker = "<!-- endsect:categories -->"
        generated_blocks: list[str] = []
        categories = section_meta.get("categories", [])

        for category in categories:
            category_data = state_section.get(category)

            if category_data is None or category_data.get("type", "") != "cdn_category":
                debug_log(f"Category '{category}' is missing or invalid.")
                continue

            # Flag category level based on if category name has a prefix of any other cateogories + .
            parent_categories = sorted([other for other in categories if other != category and category.startswith(other + ".")], key=len, reverse=True)
            parent_category = parent_categories[0] if parent_categories else None

            header_tag = "h3" if parent_category else "h2"
            category_name = category.removeprefix(parent_category + ".") if parent_category else category

            html_schema = category_data.get("html_schema", "")
            fields = category_data.get("fields", [])
            defaults = category_data.get("defaults", {})

            block_lines = [f"<{header_tag}>{category_name}</{header_tag}>"]

            for item in category_data.get("items", []):
                item_html = html_schema
                for field in fields:
                    value = item.get(field, defaults.get(field, ""))
                    item_html = item_html.replace("{{" + field + "}}", str(value))

                block_lines.append(item_html)

            generated_blocks.append("\n".join(block_lines))

        if generated_blocks:
            replacement = "\n\n".join(generated_blocks) + "\n" + end_marker
            template = template.replace(end_marker, replacement)

        return template


def get_active_catalogs() -> dict[str, CatalogManager]:
    return {cat_type: manager for cat_type, manager in catalog_managers.items() if manager.is_initialized()}


def get_all_catalogs() -> dict[str, CatalogManager]:
    return catalog_managers


catalog_managers: dict[str, CatalogManager] = {}
debug_log(f"catalog_managers dict made: {catalog_managers}", 2)

for catalog_cfg in settings.cdn_catalogs:
    matching_categories = [category for category in settings.cdn_categories if category.cdn_category_catalog_type == catalog_cfg.cdn_catalog_type]
    try:
        catalog_managers[catalog_cfg.cdn_catalog_type] = CatalogManager(catalog_cfg, matching_categories)
    except Exception as e:
        debug_log(f"Skipping catalog {catalog_cfg.cdn_catalog_type}: {e}")