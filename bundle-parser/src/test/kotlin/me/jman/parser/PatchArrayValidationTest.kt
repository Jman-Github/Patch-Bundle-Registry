package me.jman.parser

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlin.test.Test
import kotlin.test.assertFalse
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

class PatchArrayValidationTest {
    @Test
    fun `accepts named patch objects`() {
        assertTrue(isUsablePatchArray(Json.parseToJsonElement("""[{"name":"Valid patch"}]""").jsonArray))
    }

    @Test
    fun `accepts unnamed patches and successful empty lists`() {
        for (payload in listOf("""[{"name":null,"description":"Unnamed"}]""",
            """[{"name":""}]""", """[{"name":" "}]""", """[{}]""", "[]")) {
            assertTrue(isUsablePatchArray(Json.parseToJsonElement(payload).jsonArray), payload)
        }
    }

    @Test
    fun `fallback conversion rejects malformed entries instead of manufacturing an empty list`() {
        for (payload in listOf(
            """["broken"]""", """[null]""", """[{"name":"Valid patch"},"broken"]""",
            """{"patches":[{"name":42}]}""", """{"patches":{}}""",
            """[{"name":"Patch","description":{"text":"Malformed"}}]"""
        )) {
            assertNull(convertPatchMetadataPayload(payload), payload)
        }
        assertEquals(0, assertNotNull(convertPatchMetadataPayload("[]")).size)
        assertEquals(0, assertNotNull(convertPatchMetadataPayload("""{"patches":[]}""")).size)
        assertEquals(1, assertNotNull(convertPatchMetadataPayload(
            """[{"name":null,"description":"Unnamed fallback"}]""")).size)
    }

    @Test
    fun `a versioned repository list must have usable entries before it wins fallback selection`() {
        val malformed = """{"version":"v2","patches":[{"name":"Patch","description":false}]}"""
        assertNull(parseRepositoryPatchListPayload(malformed, "v2", "v2"))
        assertNull(parseRepositoryPatchListPayload(malformed, "v2"))
        assertEquals(0, assertNotNull(parseRepositoryPatchListPayload(
            """{"version":"v2","patches":[]}""", "v2")).size)
    }

    @Test
    fun `release attachment metadata must belong to the selected version`() {
        val previousRelease = """{"version":"v1","patches":[{"name":"Old patch"}]}"""
        assertNull(convertPatchMetadataPayload(previousRelease, "v2"))
        assertNotNull(convertPatchMetadataPayload(previousRelease, "1"))
        assertNull(convertPatchMetadataPayload("""{"version":2,"patches":[]}""", "v2"))
        assertNotNull(convertPatchMetadataPayload("""{"patches":[]}""", "v2"))
        assertNotNull(convertPatchMetadataPayload("""{"version":null,"patches":[{}]}""", "v2"))
        assertNotNull(convertPatchMetadataPayload("[]", "v2"))
    }

    @Test
    fun `patch options must round trip through catalog JSON`() {
        for (option in listOf("""{"value":"\ud800"}""", """{"\udc00":true}""", """{"value":1e400}""")) {
            val payload = """[{"name":"Patch","options":[$option]}]"""
            assertFalse(isUsablePatchArray(Json.parseToJsonElement(payload).jsonArray), option)
            assertNull(convertPatchMetadataPayload(payload), option)
        }
        val integer = "9".repeat(350)
        val valid = """[{"options":["\ud83d\ude80",1e200,$integer,"Infinity",false,null]}]"""
        assertNotNull(convertPatchMetadataPayload(valid))
        assertNull(convertPatchMetadataPayload("""[{"options":[${"9".repeat(4301)}]}]"""))
    }

    @Test
    fun `rejects invalid patch entries before writing`() {
        for (payload in listOf(
            """["broken"]""",
            """[{"name":"Valid patch"},"broken"]""",
            """[null]""",
            """[{"name":42}]""",
            """[{"name":"Patch","description":false}]""",
        )) {
            assertFalse(isUsablePatchArray(Json.parseToJsonElement(payload).jsonArray), payload)
        }
    }
}
