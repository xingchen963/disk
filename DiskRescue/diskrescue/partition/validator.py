*** Begin Patch
*** Update File: DiskRescue/diskrescue/partition/validator.py
@@
     if usable_end <= usable_start:
         errors.append("usable range is empty or inverted")
+    if not isinstance(layout.geometry_verified, bool):
+        errors.append("geometry_verified must be a boolean")
@@
     reserved = sorted(layout.metadata_extents, key=lambda extent: extent.start_bytes)
     previous_reserved_end = -1
     for index, extent in enumerate(reserved):
+        if extent.start_bytes < 0 or extent.size_bytes <= 0:
+            errors.append(f"metadata extent {index + 1}: must have a non-negative start and positive size")
+            continue
+        if extent.start_bytes < usable_start or extent.end_bytes_exclusive > usable_end:
+            errors.append(f"metadata extent {index + 1}: falls outside the usable table range")
         if extent.end_bytes_exclusive > disk.size_bytes:
             errors.append(f"metadata extent {index + 1}: exceeds disk capacity")
*** End Patch