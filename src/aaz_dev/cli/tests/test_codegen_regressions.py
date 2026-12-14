import inspect
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from cli.api import _cmds
from cli.controller.az_atomic_profile_builder import AzAtomicProfileBuilder
from cli.controller.az_module_manager import AzMainManager, AzModuleManager
from cli.controller.az_operation_generator import AzHttpOperationGenerator
from cli.controller.az_profile_generator import AzProfileGenerator
from command.model.configuration import (
    CMDClsSchemaBase, CMDHttpAction, CMDHttpOperation, CMDHttpRequest, CMDHttpRequestHeader, CMDHttpResponse,
    CMDHttpResponseJsonBody, CMDResponseJson,
)
from swagger.controller.command_generator import SwaggerCommandGenerator
from swagger.model.specs import SwaggerSpecs, TypeSpecResourceProvider
from utils.config import Config
from utils.plane import PlaneEnum


class CodegenRegressionTest(TestCase):
    def test_main_manager_detects_command_module_without_setup_py(self):
        with TemporaryDirectory() as folder:
            modules = Path(folder) / "src" / "azure-cli" / "azure" / "cli" / "command_modules"
            (modules / "search").mkdir(parents=True)
            (modules / "search" / "__init__.py").write_text("", encoding="utf-8")
            (modules / "empty").mkdir()
            with patch.object(Config, "CLI_PATH", folder):
                manager = AzMainManager()
            self.assertTrue(manager.has_module("search"))
            self.assertFalse(manager.has_module("empty"))
            self.assertFalse(manager.has_module("missing"))

    def test_header_with_only_client_request_id_generates_no_args(self):
        header = CMDHttpRequestHeader()
        header.client_request_id = "x-ms-client-request-id"
        header.params = []
        self.assertEqual(header.generate_args(ref_args=[]), [])
        header.params = None
        self.assertEqual(header.generate_args(ref_args=[]), [])

    def test_error_response_without_schema_is_ignored(self):
        def response(status_codes, is_error=False, error_format=None):
            resp = CMDHttpResponse()
            resp.status_codes = status_codes
            resp.is_error = is_error
            if error_format:
                schema = CMDClsSchemaBase()
                schema._type = f"@{error_format}"
                resp.body = CMDHttpResponseJsonBody()
                resp.body.json = CMDResponseJson()
                resp.body.json.schema = schema
            return resp

        op = CMDHttpOperation()
        op.operation_id = "QueryKeys_Delete"
        op.http = CMDHttpAction()
        op.http.path = "/subscriptions/{subscriptionId}/deleteQueryKey/{key}"
        op.http.request = CMDHttpRequest()
        op.http.request.method = "delete"
        op.http.responses = [
            response([200, 204]),
            response([404], is_error=True),
            response(None, is_error=True, error_format="MgmtErrorFormat"),
        ]

        SwaggerCommandGenerator.format_http_operation(op, "$Instance")
        self.assertEqual(len(op.http.responses), 3)
        generator = AzHttpOperationGenerator("QueryKeysDelete", SimpleNamespace(), op, None)
        self.assertEqual(generator.error_format, "MgmtErrorFormat")
    def test_patch_generation_preserves_files_missing_from_aaz(self):
        with TemporaryDirectory() as folder:
            group_folder = Path(folder) / "latest" / "test"
            group_folder.mkdir(parents=True)
            stale_file = group_folder / "_stale.py"
            stale_file.write_text("stale\n", encoding="utf-8")
            (group_folder / "_current.py").write_text("current\n", encoding="utf-8")
            (group_folder / "__init__.py").write_text("", encoding="utf-8")
            (group_folder / "__cmd_group.py").write_text("", encoding="utf-8")
            profile = SimpleNamespace(profile_folder_name="latest", command_groups=None)
            command_group = SimpleNamespace(
                names=["test"],
                command_groups=None,
                commands={"current": SimpleNamespace(names=["test", "current"], cfg=None)},
                wait_command=None,
                register_info=None,
                help=SimpleNamespace(short="Test", long=None),
            )

            generator = AzProfileGenerator(folder, profile, by_patch=True)
            generator._generate_by_command_group("latest", command_group)
            generator.save()

            self.assertTrue(stale_file.exists())
            self.assertIn("from ._stale import *", (group_folder / "__init__.py").read_text(encoding="utf-8"))

    def test_patch_generation_accepts_removed_command_version(self):
        with patch("cli.controller.az_atomic_profile_builder.AAZSpecsManager"):
            builder = AzAtomicProfileBuilder("test", by_patch=True)
        old_version = SimpleNamespace(
            name="new", stage=None, examples=None,
            resources=[SimpleNamespace(to_primitive=lambda: {"plane": PlaneEnum.Mgmt, "id": "/test"})],
        )
        builder._aaz_spec_manager = SimpleNamespace(find_command=lambda *args: SimpleNamespace(
            versions=[old_version],
            help=SimpleNamespace(short="Test", lines=None),
        ))

        command = builder._build_command_from_aaz("test", "show", version_name="old", load_cfg=False)

        self.assertEqual(command.version, "new")

    def test_generate_rejects_incomplete_selections_before_updating_cli(self):
        resources = {"/test": {"v1": object()}}
        good = SimpleNamespace(name="Good", default_tag="v1", get_resource_map_by_tag=lambda _: resources)
        missing = SimpleNamespace(name="Missing", default_tag=None)
        typespec = TypeSpecResourceProvider("Test", [], None)
        reader = SimpleNamespace(iter_commands=lambda: iter([
            (["test", "show"], SimpleNamespace(version="v1")),
        ]))
        empty_reader = SimpleNamespace(iter_commands=lambda: iter([]))

        cases = [
            ("no providers", [], reader, False, False),
            ("typespec only", [typespec], reader, False, False),
            ("missing tag", [missing], reader, False, False),
            ("partial selection", [good, missing], reader, False, False),
            ("missing models", [good], None, False, False),
            ("no commands", [good], empty_reader, False, False),
            ("valid selection", [good], reader, True, False),
            ("valid selection to azure-cli", [good], reader, True, True),
        ]
        with TemporaryDirectory() as folder:
            (Path(folder) / "specification" / "test").mkdir(parents=True)
            for name, providers, cfg_reader, valid, to_main in cases:
                with self.subTest(name=name):
                    module_manager = SimpleNamespace(
                        get_resource_providers=lambda: providers,
                        get_openapi_resource_provider=lambda name: next(r for r in providers if r.name == name),
                    )
                    discovery = SimpleNamespace(get_module_manager=lambda *args: module_manager)
                    with patch.object(Config, "SWAGGER_PATH", folder), \
                            patch.object(Config, "CLI_PATH", folder if to_main else None), \
                            patch.object(Config, "CLI_EXTENSION_PATH", folder), \
                            patch.object(_cmds, "SwaggerSpecsManager", return_value=discovery), \
                            patch.object(_cmds, "WorkspaceManager") as workspaces, \
                            patch.object(_cmds, "AAZSpecsManager") as aaz, \
                            patch.object(_cmds, "AzMainManager") as mains, \
                            patch.object(_cmds, "AzExtensionManager") as extensions:
                        workspaces.new.return_value.is_in_memory = True
                        workspaces.new.return_value.iter_command_tree_nodes.return_value = []
                        workspaces.new.return_value.iter_command_tree_leaves.return_value = []
                        aaz.return_value.load_resource_cfg_reader.return_value = cfg_reader
                        manager = (mains if to_main else extensions).return_value
                        manager.has_module.return_value = True
                        manager.load_module.return_value = SimpleNamespace(profiles={})
                        if valid:
                            inspect.unwrap(_cmds.generate.callback)("test", "test")
                            manager.update_module.assert_called_once()
                            (extensions if to_main else mains).assert_not_called()
                            profile = manager.update_module.call_args.args[1]["latest"]
                            self.assertEqual(profile.command_groups["test"].commands["show"].version, "v1")
                        else:
                            with self.assertRaises(SystemExit) as error:
                                inspect.unwrap(_cmds.generate.callback)("test", "test")
                            self.assertEqual(error.exception.code, 1)
                            manager.update_module.assert_not_called()
                            manager.create_new_mod.assert_not_called()
                            if name in ("no providers", "typespec only", "missing tag", "partial selection"):
                                workspaces.new.assert_not_called()

    def test_submodules_preserve_typespec_and_openapi_layouts(self):
        for plane, segment in ((PlaneEnum.Mgmt, "resource-manager"), (PlaneEnum._Data, "data-plane")):
            with self.subTest(plane=plane), TemporaryDirectory() as folder:
                root = Path(folder) / "specification" / "test"
                entry = root / "Service.TypeSpec"
                entry.mkdir(parents=True)
                (entry / "main.tsp").write_text(
                    ("@armProviderNamespace\n" if plane == PlaneEnum.Mgmt else "") +
                    "namespace Test.Service;\n", encoding="utf-8",
                )
                (entry / "tspconfig.yaml").write_text("{}\n", encoding="utf-8")
                specs = SwaggerSpecs(folder)
                get_module = specs.get_mgmt_plane_module if plane == PlaneEnum.Mgmt else specs.get_data_plane_module
                with patch.object(Config, "SWAGGER_PATH", folder):
                    self.assertEqual(Path(get_module("test", plane=plane).folder_path), root)
                    module = get_module("test", entry.name, plane=plane)
                    self.assertIsNotNone(module)
                    self.assertEqual(Path(module.folder_path), entry)
                    providers = module.get_resource_providers()
                    self.assertEqual([r.name for r in providers], ["Test.Service"])
                    self.assertEqual(len(providers[0].entry_files), 1)

                    (root / segment / entry.name).mkdir(parents=True)
                    module = get_module("test", entry.name, plane=plane)
                    self.assertEqual(Path(module.folder_path), entry)
                    self.assertEqual([r.name for r in module.get_resource_providers()], ["Test.Service"])

                    nested = root / segment / "group" / "nested"
                    (nested / "Test.Provider" / "stable").mkdir(parents=True)
                    (root / "group").mkdir()
                    module = get_module("test", "group", "nested", plane=plane)
                    self.assertEqual(Path(module.folder_path), nested)
                    self.assertEqual(module.names, ["test", "group", "nested"])
                    self.assertEqual([r.name for r in module.get_resource_providers()], ["Test.Provider"])
                    self.assertIsNone(get_module("test", "missing", plane=plane))

    def test_patch_checks_called_loaders_not_import_text(self):
        plain = "class Loader:\n    def load_command_table(self, args):\n        return {}\n"
        helper = (
            "    def _load(self, args):\n"
            "        from azure.cli.core.aaz import {loader}\n"
            "        {loader}(self, 'test.aaz', args)\n"
        )
        cases = [
            ("plain", plain, True),
            ("comment", plain + "    # from azure.cli.core.aaz import load_aaz_command_table\n", True),
            ("unused import", "from azure.cli.core.aaz import load_aaz_command_table\n" + plain, True),
            ("unused helper", plain + helper.format(loader="load_aaz_command_table"), True),
            ("nested unused helper", plain.replace(
                "        return {}",
                "        def unused():\n"
                "            from azure.cli.core.aaz import load_aaz_command_table\n"
                "            load_aaz_command_table(self, 'test.aaz', args)\n"
                "        return {}",
            ), True),
        ]
        for loader in ("load_aaz_command_table", "load_aaz_command_table_args_guided"):
            cases.append((loader, plain.replace("return {}", "return self._load(args)") +
                          helper.format(loader=loader), False))
            cases.append((loader + " alias",
                          "from azure.cli.core.aaz import " + loader + " as load_commands\n" +
                          plain.replace("return {}", "return load_commands(self, 'test.aaz', args)"), False))
        cases.append(("helper cycle", plain.replace("return {}", "return self._load(args)") +
                      "    def _load(self, args):\n        return self.load_command_table(args)\n", True))
        with TemporaryDirectory() as folder:
            init = Path(folder) / "__init__.py"
            manager = AzModuleManager()
            manager.get_aaz_path = lambda _: str(Path(folder) / "aaz")
            for name, source, needs_patch in cases:
                with self.subTest(name=name):
                    init.write_text(source, encoding="utf-8")
                    patches = list(manager._patch_module("test"))
                    self.assertEqual(len(patches), int(needs_patch))
                    if patches:
                        compile(patches[0][1], str(init), "exec")
                        init.write_text(patches[0][1], encoding="utf-8")
                        self.assertEqual(list(manager._patch_module("test")), [])
