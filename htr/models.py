from django.db import models
from django.contrib.auth.models import User
import os
from datetime import datetime
from django.conf import settings



def user_upload_path(instance, filename):
    timestamp = datetime.now().strftime('%Y%m%d%H%M%S%f')
    return os.path.join('uploads', timestamp, filename)



class UploadedImage(models.Model):
    ## for tab / accordian locks
    STATUS_CHOICES = [
        ("uploaded", "Uploaded"),
        ("preprocessed", "Preprocessed"),
        ("segmented", "Segmented"), 
        ("ocr_done", "OCR Complete")
    ]

    user = models.ForeignKey(User, on_delete = models.CASCADE) # this field will link the uploaded image to the user who uploaded it, and if the user is deleted, the image will also be deleted
    
    ## for saving in the media folder
    original_image = models.ImageField(upload_to=user_upload_path) # file path of the image the user uploads
    processed = models.ImageField(upload_to = "processed/", blank = True, null = True) # this field will store the file path of the image after preprocessing
    original_backup = models.ImageField(upload_to="backups/", blank=True, null=True)
    locked_image = models.ImageField(upload_to="locked/", blank=True, null=True)

    uploaded_at = models.DateTimeField(auto_now_add=True) # timestamp of when the image was uploaded
    updated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default = "uploaded")

    preprocessing_settings = models.JSONField(default=dict, blank=True)
    line_coordinates = models.JSONField(default=list, blank=True)
    ocr_predictions = models.JSONField(default=list, blank=True)
    ocr_stale = models.BooleanField(default=False)
    line_padding = models.JSONField(default=dict, blank=True)

    ai_summary = models.TextField(blank=True, default='')
    ai_explanation = models.JSONField(default=dict, blank=True)
    ai_outputs = models.JSONField(default=dict, blank=True)

    ocr_partial = models.JSONField(default=list, blank=True)


    @property
    def filename(self):
        return os.path.basename(self.original_image.name)

    @property
    def file_label(self):
        ext = os.path.splitext(self.original_image.name)[1].lower()  # gets '.png', '.jpg', etc - 
        return f"image{ext}"
    

class Batch(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='batches')  # deleting the user deletes their batches
    name = models.CharField(max_length=200)
    documents = models.ManyToManyField(UploadedImage, related_name='batches', blank=True)  # one document can be in several batches
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']  # newest batch first in the sidebar

    def __str__(self):
        return self.name

## for api keys
class UserApiKeys(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='api_keys')
    netways_key = models.CharField(max_length=500, blank=True)   # Qwen + GPT-OSS
    gemini_key = models.CharField(max_length=500, blank=True)
    netways_key_updated = models.DateTimeField(null=True, blank=True)
    gemini_key_updated = models.DateTimeField(null=True, blank=True)
    