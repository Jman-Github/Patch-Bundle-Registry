package me.jman.parser

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull

class CompatiblePackagesSanitizationTest {
    @Test fun `fallback conversion preserves unrestricted and empty versions`() {
        val metadata = Json.parseToJsonElement("""
            [{"name":"unrestricted","versions":null},{"name":"empty","versions":[]},
             {"name":"omitted"},{"name":"no-targets","targets":[]},
             {"name":"restricted","versions":["1.0"]}]
        """).jsonArray
        val result = convertCompatibilityArray(metadata).jsonObject
        assertEquals(JsonNull, result["unrestricted"])
        assertEquals(JsonNull, result["omitted"])
        assertEquals(0, result.getValue("empty").jsonArray.size)
        assertEquals(0, result.getValue("no-targets").jsonArray.size)
        assertEquals("1.0", result.getValue("restricted").jsonArray.single().jsonPrimitive.content)
        val patch = assertNotNull(convertPatchMetadataPayload(
            """[{"name":"Patch","compatiblePackages":{"com.any":null,"com.none":[]}}]"""
        )).single().jsonObject
        assertEquals(JsonNull, patch.getValue("compatiblePackages").jsonObject["com.any"])
        assertEquals(0, patch.getValue("compatiblePackages").jsonObject.getValue("com.none").jsonArray.size)
    }

    @Test fun `fallback keeps repeated restricted and unrestricted package links`() {
        val compatible = Json.parseToJsonElement("""[
            {"name":"com.app","versions":["1.0","1.0"]},
            {"name":"com.app","versions":["2.0","1.0"]},
            {"name":"com.app","versions":null}
        ]""").jsonArray
        val entries = convertCompatibilityArray(compatible).jsonArray.map { it.jsonObject }
        assertEquals(JsonNull, entries.first()["versions"])
        assertEquals(listOf("1.0", "2.0"), entries.last().getValue("versions").jsonArray.map { it.jsonPrimitive.content })
    }

    @Test fun `unusable package aliases preserve valid named compatibility`() {
        for (alias in listOf("\"\"", "\"  \"", "null", "123", "{}")) {
            val packages = Json.parseToJsonElement(
                """[{"name":"com.example.app","packageName":$alias,"versions":["1.0"]}]"""
            ).jsonArray
            val converted = convertCompatibilityArray(packages).jsonObject
            assertEquals(setOf("com.example.app"), converted.keys)
            assertEquals("1.0", converted.getValue("com.example.app").jsonArray.single().jsonPrimitive.content)
            val sanitized = compatiblePackage("""[{"compatiblePackages":$packages}]""")
            assertEquals("com.example.app", sanitized.getValue("name").jsonPrimitive.content)
            assertEquals("1.0", sanitized.getValue("versions").jsonArray.single().jsonPrimitive.content)
        }
    }

    @Test fun `bare package names preserve unrestricted compatibility alongside versioned packages`() {
        val packages = Json.parseToJsonElement(
            """["com.bare",{"name":"com.versioned","versions":["2.0"]}]"""
        ).jsonArray
        val converted = convertCompatibilityArray(packages).jsonObject
        assertEquals(JsonNull, converted["com.bare"])
        assertEquals("2.0", converted.getValue("com.versioned").jsonArray.single().jsonPrimitive.content)

        val patches = Json.parseToJsonElement("""[{"compatiblePackages":$packages}]""").jsonArray
        val sanitized = sanitizeCompatiblePackages(patches).single().jsonObject.getValue("compatiblePackages").jsonArray
        assertEquals(listOf("com.bare", "com.versioned"), sanitized.map { it.jsonObject.getValue("name").jsonPrimitive.content })
        assertEquals(JsonNull, sanitized.first().jsonObject["versions"])
        assertEquals("2.0", sanitized.last().jsonObject.getValue("versions").jsonArray.single().jsonPrimitive.content)
    }

    @Test fun `present targets without usable versions never imply unrestricted compatibility`() {
        for (targets in listOf("null", "false", "{}", "[]", """[{"version":" "}]""")) {
            val array = Json.parseToJsonElement("""[{"name":"com.app","targets":$targets}]""").jsonArray
            assertEquals(Json.parseToJsonElement("[]"), convertCompatibilityArray(array).jsonObject["com.app"])
            val sanitized = compatiblePackage("""[{"compatiblePackages":$array}]""")
            assertEquals(Json.parseToJsonElement("[]"), sanitized["versions"], targets)
        }
    }

    @Test fun `invalid package names do not hide valid siblings`() {
        val packages = Json.parseToJsonElement(
            """[{"name":{}},{"name":123},{"name":" "},{"name":"com.valid","versions":["1"]}]"""
        ).jsonArray
        val converted = convertCompatibilityArray(packages).jsonObject
        assertEquals(setOf("com.valid"), converted.keys)
        val patches = Json.parseToJsonElement("""[{"compatiblePackages":$packages}]""").jsonArray
        val sanitized = sanitizeCompatiblePackages(patches).single().jsonObject.getValue("compatiblePackages").jsonArray
        assertEquals("com.valid", sanitized.single().jsonObject.getValue("name").jsonPrimitive.content)
    }

    @Test fun `scalar compatibility cannot become unrestricted metadata`() {
        for (value in listOf("false", "42", "\"com.example.app\"")) {
            val patches = """[{"name":"Patch","compatiblePackages":$value}]"""
            assertNull(convertPatchMetadataPayload(patches))
            assertNull(parseRepositoryPatchListPayload("""{"version":"1","patches":$patches}""", "1"))
        }
    }

    @Test fun `wholly invalid package lists cannot become unrestricted metadata`() {
        val patches = """[{"name":"Patch","compatiblePackages":[{"name":{}},42]}]"""
        assertNull(convertPatchMetadataPayload(patches))
        assertNull(parseRepositoryPatchListPayload("""{"version":"1","patches":$patches}""", "1"))
    }

    @Test fun `stored package arrays must have canonical names and version restrictions`() {
        for (entries in listOf(
            """[{"name":"com.example","versions":[true]}]""",
            """[{"name":"com.example"},null]""",
            """[{"packageName":"com.example"}]""",
            """["com.example"]"""
        )) {
            val patches = Json.parseToJsonElement("""[{"compatiblePackages":$entries}]""").jsonArray
            assertEquals(true, isUsablePatchArray(patches))
            assertEquals(false, isUsablePatchArray(patches, stored = true), entries)
            assertEquals(true, isUsablePatchArray(sanitizeCompatiblePackages(patches), stored = true))
        }
    }

    @Test fun `package maps preserve only valid version restrictions when published`() {
        val patches = Json.parseToJsonElement("""
            [{"name":"Patch","compatiblePackages":{
                "com.any":null,"com.none":false,"com.number":42,"com.text":"1.0",
                "com.mixed":[{},false,null,2,"3"]
            }}]
        """).jsonArray
        assertEquals(false, isUsablePatchArray(patches, stored = true))
        val normalized = sanitizeCompatiblePackages(patches)
        assertEquals(true, isUsablePatchArray(normalized, stored = true))
        val packages = normalized.single().jsonObject["compatiblePackages"]
        assertEquals(Json.parseToJsonElement("""
            {"com.any":null,"com.none":[],"com.number":[42],"com.text":"1.0","com.mixed":[2,"3"]}
        """), packages)
    }

    @Test fun `malformed publisher fields preserve valid version restrictions`() {
        val packages = """[{"name":"com.app","versions":[{},null,false,42,"1.5"]}]"""
        val payload = """[{"name":"Patch","compatiblePackages":$packages,"excluded":{}}]"""
        val converted = assertNotNull(convertPatchMetadataPayload(payload)).single().jsonObject
        assertEquals("true", converted.getValue("use").jsonPrimitive.content)
        val versions = converted.getValue("compatiblePackages").jsonObject.getValue("com.app").jsonArray
        assertEquals(listOf("42", "1.5"), versions.map { it.jsonPrimitive.content })
        val sanitized = compatiblePackage(payload).getValue("versions")
        assertEquals(Json.parseToJsonElement("""[42,"1.5"]"""), sanitized)
    }

    private fun compatiblePackage(json: String) = sanitizeCompatiblePackages(
        Json.parseToJsonElement(json).jsonArray
    )[0].jsonObject["compatiblePackages"]!!.jsonArray[0].jsonObject

    @Test
    fun `derives missing versions from targets`() {
        val result = compatiblePackage(
            """[{"compatiblePackages":[{"name":"RailOne","packageName":"org.cris.aikyam","targets":[{"version":"2.1.62"},{"version":null},{"version":"2.1.62"},{"version":"2.1.63"}]}]}]"""
        )

        assertEquals(listOf("2.1.62", "2.1.63"), result["versions"]!!.jsonArray.map { it.jsonPrimitive.content })
        assertNotNull(result["targets"])
    }

    @Test
    fun `preserves explicit versions instead of targets`() {
        val result = compatiblePackage(
            """[{"compatiblePackages":[{"name":"RailOne","versions":["explicit"],"targets":[{"version":"2.1.62"}]}]}]"""
        )

        assertEquals(listOf("explicit"), result["versions"]!!.jsonArray.map { it.jsonPrimitive.content })
    }

    @Test
    fun `release metadata conversion derives missing versions from targets`() {
        val compatiblePackages = Json.parseToJsonElement(
            """[{"name":"RailOne","targets":[{"version":"2.1.62"},{"version":null},{"version":"2.1.62"}]}]"""
        ).jsonArray

        val result = convertCompatibilityArray(compatiblePackages).jsonObject

        assertEquals(
            listOf("2.1.62"),
            result["RailOne"]!!.jsonArray.map { it.jsonPrimitive.content }
        )
    }

    @Test
    fun `preserves explicit null versions`() {
        val result = compatiblePackage(
            """[{"compatiblePackages":[{"name":"RailOne","versions":null,"targets":[{"version":"2.1.62"}]}]}]"""
        )

        assertEquals(JsonNull, result["versions"])
    }
}
